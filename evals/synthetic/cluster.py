"""A hand-written Online Boutique cluster for synthetic scenarios, served to the real tool handlers.

Objects are written as Kubernetes API JSON and turned into the official client's model objects, so the
handlers read exactly the types a live cluster returns. Prometheus, Loki and GitHub are answered from
per-story functions behind respx, at the HTTP level the tools use.
"""

import hashlib
import json
import math
import random
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

from kubernetes.client import ApiClient
from kubernetes.client.exceptions import ApiException

NS = "boutique"
IMAGE = "us-central1-docker.pkg.dev/google-samples/microservices-demo/{}:v0.10.2"
SAFE = "bcdfghjklmnpqrstvwxz2456789"
_API = ApiClient()


def model(data: dict[str, Any], kind: str) -> Any:
    """`data` (API JSON) as the client model `kind`, e.g. V1Deployment."""
    return _API._ApiClient__deserialize(data, kind)  # type: ignore[attr-defined]  # the client's own decoder


def iso(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_id(seed: str, n: int) -> str:
    """A deterministic name suffix in the alphabet controllers use."""
    digest = hashlib.sha256(seed.encode()).digest()
    return "".join(SAFE[b % len(SAFE)] for b in digest[:n])


# Online Boutique v0.10.2 (release/kubernetes-manifests.yaml): port, probe, env, requests, limits.
_ADDR = {
    "PRODUCT_CATALOG_SERVICE_ADDR": "productcatalogservice:3550",
    "CURRENCY_SERVICE_ADDR": "currencyservice:7000",
    "CART_SERVICE_ADDR": "cartservice:7070",
    "RECOMMENDATION_SERVICE_ADDR": "recommendationservice:8080",
    "SHIPPING_SERVICE_ADDR": "shippingservice:50051",
    "CHECKOUT_SERVICE_ADDR": "checkoutservice:5050",
    "AD_SERVICE_ADDR": "adservice:9555",
    "PAYMENT_SERVICE_ADDR": "paymentservice:50051",
    "EMAIL_SERVICE_ADDR": "emailservice:5000",
}


def _addr(*names: str) -> dict[str, str]:
    return {n: _ADDR[n] for n in names}


OB: dict[str, dict[str, Any]] = {
    "adservice": {
        "port": 9555,
        "env": {"PORT": "9555"},
        "requests": ("200m", "180Mi"),
        "limits": ("300m", "300Mi"),
        "delay": 20,
        "period": 15,
    },
    "cartservice": {
        "port": 7070,
        "env": {"REDIS_ADDR": "redis-cart:6379"},
        "requests": ("200m", "64Mi"),
        "limits": ("300m", "128Mi"),
        "delay": 15,
    },
    "checkoutservice": {
        "port": 5050,
        "env": {
            "PORT": "5050",
            **_addr(
                "PRODUCT_CATALOG_SERVICE_ADDR",
                "SHIPPING_SERVICE_ADDR",
                "PAYMENT_SERVICE_ADDR",
                "EMAIL_SERVICE_ADDR",
                "CURRENCY_SERVICE_ADDR",
                "CART_SERVICE_ADDR",
            ),
        },
        "requests": ("100m", "64Mi"),
        "limits": ("200m", "128Mi"),
    },
    "currencyservice": {
        "port": 7000,
        "env": {"PORT": "7000", "DISABLE_PROFILER": "1"},
        "requests": ("100m", "64Mi"),
        "limits": ("200m", "128Mi"),
    },
    "emailservice": {
        "port": 8080,
        "service_port": 5000,
        "env": {"PORT": "8080", "DISABLE_PROFILER": "1"},
        "requests": ("100m", "64Mi"),
        "limits": ("200m", "128Mi"),
    },
    "frontend": {
        "port": 8080,
        "service_port": 80,
        "http_probe": "/_healthz",
        "env": {
            "PORT": "8080",
            **_addr(
                "PRODUCT_CATALOG_SERVICE_ADDR",
                "CURRENCY_SERVICE_ADDR",
                "CART_SERVICE_ADDR",
                "RECOMMENDATION_SERVICE_ADDR",
                "SHIPPING_SERVICE_ADDR",
                "CHECKOUT_SERVICE_ADDR",
                "AD_SERVICE_ADDR",
            ),
            "ENV_PLATFORM": "local",
            "ENABLE_PROFILER": "0",
        },
        "requests": ("100m", "64Mi"),
        "limits": ("200m", "128Mi"),
        "delay": 10,
    },
    "loadgenerator": {
        "port": None,
        "container": "main",
        "env": {"FRONTEND_ADDR": "frontend:80", "USERS": "10", "RATE": "1"},
        "requests": ("300m", "256Mi"),
        "limits": ("500m", "512Mi"),
    },
    "paymentservice": {
        "port": 50051,
        "env": {"PORT": "50051", "DISABLE_PROFILER": "1"},
        "requests": ("100m", "64Mi"),
        "limits": ("200m", "128Mi"),
    },
    "productcatalogservice": {
        "port": 3550,
        "env": {"PORT": "3550", "DISABLE_PROFILER": "1"},
        "requests": ("100m", "64Mi"),
        "limits": ("200m", "128Mi"),
    },
    "recommendationservice": {
        "port": 8080,
        "env": {"PORT": "8080", "DISABLE_PROFILER": "1", **_addr("PRODUCT_CATALOG_SERVICE_ADDR")},
        "requests": ("100m", "220Mi"),
        "limits": ("200m", "450Mi"),
    },
    "redis-cart": {
        "port": 6379,
        "tcp_probe": True,
        "container": "redis",
        "image": "redis:alpine",
        "env": {},
        "requests": ("70m", "200Mi"),
        "limits": ("125m", "256Mi"),
        "delay": 0,
        "period": 5,
    },
    "shippingservice": {
        "port": 50051,
        "env": {"PORT": "50051", "DISABLE_PROFILER": "1"},
        "requests": ("100m", "64Mi"),
        "limits": ("200m", "128Mi"),
    },
}


def probe(spec: dict[str, Any]) -> dict[str, Any] | None:
    if spec.get("port") is None:
        return None
    base = {
        "initialDelaySeconds": spec.get("delay", 10),
        "periodSeconds": spec.get("period", 10),
        "timeoutSeconds": 1,
        "successThreshold": 1,
        "failureThreshold": 3,
    }
    if spec.get("http_probe"):
        action = {
            "httpGet": {
                "path": spec["http_probe"],
                "port": spec["port"],
                "scheme": "HTTP",
                "httpHeaders": [{"name": "Cookie", "value": "shop_session-id=x-readiness-probe"}],
            }
        }
    elif spec.get("tcp_probe"):
        action = {"tcpSocket": {"port": spec["port"]}}
    else:
        action = {"grpc": {"port": spec["port"], "service": ""}}
    return base | action


def container(service: str, **changes: Any) -> dict[str, Any]:
    """The Online Boutique container of `service` as API JSON, with `changes` applied to the spec first:
    image, env (dict), requests/limits ((cpu, memory), a None drops one), readiness/liveness (probe JSON),
    env_from (list)."""
    spec = OB[service] | changes
    requests = {k: v for k, v in zip(("cpu", "memory"), spec["requests"], strict=True) if v is not None}
    limits = {k: v for k, v in zip(("cpu", "memory"), spec["limits"], strict=True) if v is not None}
    c: dict[str, Any] = {
        "name": spec.get("container", "server"),
        "image": spec.get("image") or IMAGE.format(service),
        "env": [{"name": k, "value": v} for k, v in spec["env"].items()],
        "resources": {"requests": requests, "limits": limits},
    }
    if spec.get("port") is not None:
        c["ports"] = [{"containerPort": spec["port"], "protocol": "TCP"}]
    default = probe(spec)
    for key in ("readiness", "liveness"):
        value = spec.get(key, default)
        if value is not None:
            c[f"{key}Probe"] = value
    if spec.get("env_from"):
        c["envFrom"] = spec["env_from"]
    return c


@dataclass
class Revision:
    hash: str
    number: int
    created: datetime
    containers: list[dict[str, Any]]
    replicas: int
    volumes: list[dict[str, Any]] | None = None


@dataclass
class Pod:
    name: str
    revision: Revision
    node: str
    created: datetime
    statuses: list[dict[str, Any]]
    phase: str = "Running"
    ready: bool = True
    ip: str = "10.244.1.10"


def running(
    name: str = "server",
    *,
    started: datetime,
    ready: bool = True,
    restarts: int = 0,
    last: dict[str, Any] | None = None,
) -> dict[str, Any]:
    status: dict[str, Any] = {
        "name": name,
        "ready": ready,
        "restartCount": restarts,
        "image": "",
        "imageID": "",
        "state": {"running": {"startedAt": iso(started)}},
    }
    if last is not None:
        status["lastState"] = {"terminated": last}
    return status


def waiting(
    reason: str,
    message: str,
    name: str = "server",
    *,
    restarts: int = 0,
    last: dict[str, Any] | None = None,
) -> dict[str, Any]:
    status: dict[str, Any] = {
        "name": name,
        "ready": False,
        "restartCount": restarts,
        "image": "",
        "imageID": "",
        "state": {"waiting": {"reason": reason, "message": message}},
    }
    if last is not None:
        status["lastState"] = {"terminated": last}
    return status


def terminated(reason: str, exit_code: int, started: datetime, finished: datetime) -> dict[str, Any]:
    return {
        "reason": reason,
        "exitCode": exit_code,
        "startedAt": iso(started),
        "finishedAt": iso(finished),
    }


@dataclass
class Namespace:
    deployments: list[Any] = field(default_factory=list)
    statefulsets: list[Any] = field(default_factory=list)
    daemonsets: list[Any] = field(default_factory=list)
    replicasets: list[Any] = field(default_factory=list)
    pods: list[Any] = field(default_factory=list)
    services: list[Any] = field(default_factory=list)
    events: list[Any] = field(default_factory=list)
    configmaps: list[dict[str, Any]] = field(default_factory=list)
    ingresses: list[Any] = field(default_factory=list)


class Cluster:
    """Namespaces of model objects, and fakes of the three client APIs `Kube` reads them through."""

    def __init__(self) -> None:
        self.ns: dict[str, Namespace] = defaultdict(Namespace)

    # Building

    def deployment(
        self,
        name: str,
        revisions: list[Revision],
        pods: list[Pod],
        *,
        namespace: str = NS,
        labels: dict[str, str] | None = None,
        conditions: list[dict[str, Any]] | None = None,
        desired: int | None = None,
    ) -> None:
        """A Deployment, a ReplicaSet per revision and its pods. The newest revision is the template."""
        labels = labels or {"app": name}
        uid = f"uid-deploy-{namespace}-{name}"
        current = max(revisions, key=lambda r: r.number)
        ready = sum(p.ready for p in pods)
        on_current = [p for p in pods if p.revision is current]
        desired = desired if desired is not None else max(1, len(on_current))
        if conditions is None:
            conditions = [
                {
                    "type": "Available",
                    "status": "True",
                    "reason": "MinimumReplicasAvailable",
                    "message": "Deployment has minimum availability.",
                },
                {
                    "type": "Progressing",
                    "status": "True",
                    "reason": "NewReplicaSetAvailable",
                    "message": f'ReplicaSet "{name}-{current.hash}" has successfully progressed.',
                },
            ]
        ns = self.ns[namespace]
        ns.deployments.append(
            model(
                {
                    "metadata": {
                        "name": name,
                        "namespace": namespace,
                        "uid": uid,
                        "labels": labels,
                        "annotations": {"deployment.kubernetes.io/revision": str(current.number)},
                        "creationTimestamp": iso(min(r.created for r in revisions)),
                    },
                    "spec": {
                        "replicas": desired,
                        "selector": {"matchLabels": labels},
                        "template": self._template(labels, current, with_hash=False),
                    },
                    "status": {
                        "replicas": len(pods),
                        "readyReplicas": ready,
                        "updatedReplicas": len(on_current),
                        "availableReplicas": ready,
                        "conditions": conditions,
                    },
                },
                "V1Deployment",
            )
        )
        for rev in revisions:
            rs_name = f"{name}-{rev.hash}"
            ns.replicasets.append(
                model(
                    {
                        "metadata": {
                            "name": rs_name,
                            "namespace": namespace,
                            "uid": f"uid-rs-{namespace}-{rs_name}",
                            "labels": labels | {"pod-template-hash": rev.hash},
                            "annotations": {"deployment.kubernetes.io/revision": str(rev.number)},
                            "creationTimestamp": iso(rev.created),
                            "ownerReferences": [
                                {
                                    "apiVersion": "apps/v1",
                                    "kind": "Deployment",
                                    "name": name,
                                    "uid": uid,
                                    "controller": True,
                                }
                            ],
                        },
                        "spec": {
                            "replicas": rev.replicas,
                            "selector": {"matchLabels": labels | {"pod-template-hash": rev.hash}},
                            "template": self._template(labels, rev, with_hash=True),
                        },
                        "status": {"replicas": rev.replicas},
                    },
                    "V1ReplicaSet",
                )
            )
        for pod in pods:
            owner = {
                "apiVersion": "apps/v1",
                "kind": "ReplicaSet",
                "name": f"{name}-{pod.revision.hash}",
                "uid": f"uid-rs-{namespace}-{name}-{pod.revision.hash}",
                "controller": True,
            }
            self._pod(namespace, labels | {"pod-template-hash": pod.revision.hash}, pod, owner)

    def statefulset(
        self,
        name: str,
        containers: list[dict[str, Any]],
        pods: list[Pod],
        *,
        created: datetime,
        namespace: str = NS,
    ) -> None:
        labels = {"app": name}
        uid = f"uid-sts-{namespace}-{name}"
        revision = f"{name}-{safe_id(name, 10)}"
        rev = Revision(hash=revision, number=1, created=created, containers=containers, replicas=len(pods))
        self.ns[namespace].statefulsets.append(
            model(
                {
                    "metadata": {
                        "name": name,
                        "namespace": namespace,
                        "uid": uid,
                        "labels": labels,
                        "creationTimestamp": iso(created),
                    },
                    "spec": {
                        "replicas": len(pods),
                        "serviceName": name,
                        "selector": {"matchLabels": labels},
                        "template": self._template(labels, rev, with_hash=False),
                    },
                    "status": {
                        "replicas": len(pods),
                        "readyReplicas": sum(p.ready for p in pods),
                        "currentReplicas": len(pods),
                        "updatedReplicas": len(pods),
                        "currentRevision": revision,
                        "updateRevision": revision,
                    },
                },
                "V1StatefulSet",
            )
        )
        owner = {"apiVersion": "apps/v1", "kind": "StatefulSet", "name": name, "uid": uid, "controller": True}
        for pod in pods:
            self._pod(namespace, labels | {"controller-revision-hash": revision}, pod, owner)

    def _template(self, labels: dict[str, str], rev: Revision, *, with_hash: bool) -> dict[str, Any]:
        spec: dict[str, Any] = {"containers": rev.containers, "terminationGracePeriodSeconds": 5}
        if rev.volumes:
            spec["volumes"] = rev.volumes
        metadata_labels = labels | ({"pod-template-hash": rev.hash} if with_hash else {})
        return {"metadata": {"labels": metadata_labels}, "spec": spec}

    def _pod(self, namespace: str, labels: dict[str, str], pod: Pod, owner: dict[str, Any]) -> None:
        if pod.ready:
            conditions = [
                {"type": t, "status": "True"}
                for t in ("Initialized", "Ready", "ContainersReady", "PodScheduled")
            ]
        else:
            unready = ", ".join(s["name"] for s in pod.statuses if not s["ready"])
            message = f"containers with unready status: [{unready}]"
            conditions = [
                {"type": "Initialized", "status": "True"},
                {"type": "Ready", "status": "False", "reason": "ContainersNotReady", "message": message},
                {
                    "type": "ContainersReady",
                    "status": "False",
                    "reason": "ContainersNotReady",
                    "message": message,
                },
                {"type": "PodScheduled", "status": "True"},
            ]
        self.ns[namespace].pods.append(
            model(
                {
                    "metadata": {
                        "name": pod.name,
                        "namespace": namespace,
                        "uid": f"uid-pod-{pod.name}",
                        "labels": labels,
                        "creationTimestamp": iso(pod.created),
                        "ownerReferences": [owner],
                    },
                    "spec": {
                        "nodeName": pod.node,
                        "containers": pod.revision.containers,
                        **({"volumes": pod.revision.volumes} if pod.revision.volumes else {}),
                    },
                    "status": {
                        "phase": pod.phase,
                        "podIP": pod.ip,
                        "conditions": conditions,
                        "containerStatuses": pod.statuses,
                        "startTime": iso(pod.created),
                    },
                },
                "V1Pod",
            )
        )

    def service(
        self, name: str, port: int, *, selector: dict[str, str] | None = None, namespace: str = NS
    ) -> None:
        self.ns[namespace].services.append(
            model(
                {
                    "metadata": {"name": name, "namespace": namespace},
                    "spec": {
                        "selector": selector if selector is not None else {"app": name},
                        "ports": [{"port": port, "protocol": "TCP"}],
                    },
                },
                "V1Service",
            )
        )

    def event(
        self,
        kind: str,
        name: str,
        reason: str,
        message: str,
        *,
        first: datetime,
        last: datetime | None = None,
        count: int = 1,
        type_: str = "Normal",
        namespace: str = NS,
    ) -> None:
        ev_name = f"{name}.{safe_id(name + reason + message + iso(first), 8)}"
        self.ns[namespace].events.append(
            model(
                {
                    "metadata": {"name": ev_name, "namespace": namespace, "creationTimestamp": iso(first)},
                    "involvedObject": {"kind": kind, "name": name, "namespace": namespace},
                    "type": type_,
                    "reason": reason,
                    "message": message,
                    "count": count,
                    "firstTimestamp": iso(first),
                    "lastTimestamp": iso(last or first),
                    "source": {"component": "kubelet"},
                },
                "CoreV1Event",
            )
        )

    def configmap(
        self, name: str, *, created: datetime, writes: list[tuple[str, datetime]] = (), namespace: str = NS
    ) -> None:
        self.ns[namespace].configmaps.append(
            {
                "kind": "PartialObjectMetadata",
                "apiVersion": "meta.k8s.io/v1",
                "metadata": {
                    "name": name,
                    "namespace": namespace,
                    "creationTimestamp": iso(created),
                    "managedFields": [
                        {"manager": manager, "operation": "Update", "time": iso(at)} for manager, at in writes
                    ],
                },
            }
        )

    # Client API fakes (every method takes `_request_timeout`, as `Kube` always passes it)

    def list_namespaced_event(self, namespace: str, *, _request_timeout: Any) -> Any:
        return _Items(self.ns[namespace].events)

    def list_namespaced_service(self, namespace: str, *, _request_timeout: Any) -> Any:
        return _Items(self.ns[namespace].services)

    def list_namespaced_config_map(
        self, namespace: str, *, _preload_content: bool, _headers: dict[str, str], _request_timeout: Any
    ) -> Any:
        body = {
            "kind": "PartialObjectMetadataList",
            "apiVersion": "meta.k8s.io/v1",
            "items": self.ns[namespace].configmaps,
        }
        return _Raw(json.dumps(body).encode())

    def list_namespaced_pod(
        self, namespace: str, label_selector: str | None = None, *, _request_timeout: Any
    ) -> Any:
        return _Items(self.ns[namespace].pods)

    def read_namespaced_pod(self, name: str, namespace: str, *, _request_timeout: Any) -> Any:
        return self._find(self.ns[namespace].pods, name)

    def read_namespaced_deployment(self, name: str, namespace: str, *, _request_timeout: Any) -> Any:
        return self._find(self.ns[namespace].deployments, name)

    def read_namespaced_stateful_set(self, name: str, namespace: str, *, _request_timeout: Any) -> Any:
        return self._find(self.ns[namespace].statefulsets, name)

    def read_namespaced_daemon_set(self, name: str, namespace: str, *, _request_timeout: Any) -> Any:
        return self._find(self.ns[namespace].daemonsets, name)

    def list_namespaced_deployment(self, namespace: str, *, _request_timeout: Any) -> Any:
        return _Items(self.ns[namespace].deployments)

    def list_namespaced_stateful_set(self, namespace: str, *, _request_timeout: Any) -> Any:
        return _Items(self.ns[namespace].statefulsets)

    def list_namespaced_daemon_set(self, namespace: str, *, _request_timeout: Any) -> Any:
        return _Items(self.ns[namespace].daemonsets)

    def list_namespaced_replica_set(
        self, namespace: str, label_selector: str | None = None, *, _request_timeout: Any
    ) -> Any:
        return _Items(self.ns[namespace].replicasets)

    def list_namespaced_ingress(self, namespace: str, *, _request_timeout: Any) -> Any:
        return _Items(self.ns[namespace].ingresses)

    @staticmethod
    def _find(items: list[Any], name: str) -> Any:
        found = next((o for o in items if o.metadata.name == name), None)
        if found is None:
            raise ApiException(status=404, reason="Not Found")
        return found


@dataclass
class _Items:
    items: list[Any]


@dataclass
class _Raw:
    data: bytes


def boutique(cluster: Cluster, *, now: datetime, skip: tuple[str, ...] = (), namespace: str = NS) -> None:
    """Every Online Boutique workload not in `skip`, healthy on one long-running revision, and its
    Services."""
    nodes = ("kind-worker", "kind-worker2")
    for i, service in enumerate(sorted(OB)):
        spec = OB[service]
        if service != "loadgenerator":
            cluster.service(service, spec.get("service_port", spec["port"]), namespace=namespace)
        if service == "frontend":
            cluster.service("frontend-external", 80, selector={"app": "frontend"}, namespace=namespace)
        if service in skip:
            continue
        created = now - timedelta(days=6, hours=i)
        rev = Revision(safe_id(service + "r1", 10), 1, created, [container(service)], 1)
        name = spec.get("container", "server")
        pod = Pod(
            f"{service}-{rev.hash}-{safe_id(service + 'pod', 5)}",
            rev,
            nodes[i % 2],
            created,
            [running(name, started=created + timedelta(seconds=20))],
            ip=f"10.244.{1 + i % 2}.{20 + i}",
        )
        cluster.deployment(service, [rev], [pod], namespace=namespace)


# Prometheus series and Loki lines


Series = list[tuple[dict[str, str], list[float | None]]]
# (template, workload, pods (name, created), sample times) -> series
SeriesFn = Callable[[str, str, list[tuple[str, datetime]], list[datetime]], Series | None]
# (workload, start, end) -> [(time, line)]
LinesFn = Callable[[str, datetime, datetime], list[tuple[datetime, str]]]


def wave(i: int, period: int, low: float, high: float) -> float:
    return low + (high - low) * (0.5 + 0.5 * math.sin(2 * math.pi * i / period))


def healthy_series(
    template: str, pods: list[tuple[str, datetime]], times: list[datetime], container_name: str = "server"
) -> Series:
    """What a healthy Online Boutique workload shows: no restarts or OOM kills, moderate usage, all ready.
    The HTTP templates have no series: stock Online Boutique runs without Istio."""
    if template.startswith("http_"):
        return []
    if template == "oom_kills":
        return []
    if template == "pod_ready_ratio":
        return [({}, [1.0 for _ in times])]
    out: Series = []
    for k, (name, created) in enumerate(pods):
        alive = [t >= created for t in times]
        if template == "restarts":
            values = [0.0] * len(times)
        elif template == "memory_working_set_vs_limit":
            values = [wave(i + 3 * k, 20, 0.28, 0.36) for i in range(len(times))]
        elif template == "cpu_usage_vs_limit":
            values = [wave(i + 5 * k, 15, 0.08, 0.17) for i in range(len(times))]
        elif template == "cpu_throttling_ratio":
            values = [0.01 if (i + k) % 9 == 0 else 0.0 for i in range(len(times))]
        else:
            raise ValueError(template)
        out.append(
            (
                {"pod": name, "container": container_name},
                [v if a else None for v, a in zip(values, alive, strict=True)],
            )
        )
    return out


class Spread:
    """Deterministic log-line generator: `every(...)` emits a line template on a jittered cadence."""

    def __init__(self, seed: str) -> None:
        # Deterministic on purpose: fixtures must rebuild byte for byte.
        self.rng = random.Random(seed)  # noqa: S311

    def every(
        self,
        start: datetime,
        end: datetime,
        seconds: float,
        render: Callable[[random.Random, datetime], str],
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[tuple[datetime, str]]:
        out = []
        at = start + timedelta(seconds=self.rng.uniform(0, seconds))
        while at < end:
            if (since is None or at >= since) and (until is None or at < until):
                out.append((at, render(self.rng, at)))
            at += timedelta(seconds=seconds * self.rng.uniform(0.6, 1.4))
        return out


def uuid4(rng: random.Random) -> str:
    h = "".join(rng.choice("0123456789abcdef") for _ in range(32))
    return f"{h[:8]}-{h[8:12]}-4{h[13:16]}-a{h[17:20]}-{h[20:32]}"


AD_WORDS = ["clothing", "kitchen", "accessories", "footwear", "hair"]
PRODUCTS = [
    "OLJCESPC7Z",
    "66VCHSJNUP",
    "1YMWWN1N4O",
    "L9ECAV7KIM",
    "2ZYFJ3GM2N",
    "0PUK6V6EV0",
    "LS4PSXUNUM",
    "9SIQT8TOJO",
    "6E92ZMYYFZ",
]


def go_json(message: str, at: datetime, severity: str = "info", **fields: Any) -> str:
    return json.dumps(
        {
            **fields,
            "message": message,
            "severity": severity,
            "timestamp": at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        }
    )


def frontend_request(rng: random.Random, at: datetime) -> str:
    path = rng.choice(
        ["/", "/product/" + rng.choice(PRODUCTS), "/cart", "/", "/product/" + rng.choice(PRODUCTS)]
    )
    return go_json(
        "request complete",
        at,
        "debug",
        **{
            "http.req.id": uuid4(rng),
            "http.req.method": "GET",
            "http.req.path": path,
            "http.resp.bytes": rng.randint(7000, 14000),
            "http.resp.status": 200,
            "http.resp.took_ms": rng.randint(4, 60),
            "session": uuid4(rng),
        },
    )


def node_json(name: str, message: str, at: datetime, pod: str, severity: str = "info") -> str:
    return json.dumps(
        {
            "severity": severity,
            "time": int(at.timestamp() * 1000),
            "pid": 1,
            "hostname": pod,
            "name": name,
            "message": message,
        }
    )


def python_json(name: str, message: str, at: datetime, severity: str = "INFO") -> str:
    return json.dumps({"timestamp": at.timestamp(), "severity": severity, "name": name, "message": message})


def background(
    workload: str, pod: str, spread: Spread, start: datetime, end: datetime
) -> list[tuple[datetime, str]]:
    """The ordinary log lines of an Online Boutique workload under the stock loadgenerator."""
    if workload == "frontend":
        return spread.every(start, end, 4, frontend_request)
    if workload == "cartservice":
        return spread.every(
            start, end, 9, lambda r, t: f"GetCartAsync called with userId={uuid4(r)}"
        ) + spread.every(
            start,
            end,
            25,
            lambda r, t: (
                f"AddItemAsync called with userId={uuid4(r)}, productId={r.choice(PRODUCTS)}, "
                f"quantity={r.randint(1, 5)}"
            ),
        )
    if workload == "checkoutservice":
        return spread.every(
            start, end, 40, lambda r, t: go_json(f'[PlaceOrder] user_id="{uuid4(r)}" user_currency="USD"', t)
        ) + spread.every(
            start, end, 40, lambda r, t: go_json(f"payment went through (transaction_id: {uuid4(r)})", t)
        )
    if workload == "currencyservice":
        return spread.every(
            start,
            end,
            3,
            lambda r, t: node_json("currencyservice-server", "conversion request successful", t, pod),
        ) + spread.every(
            start,
            end,
            6,
            lambda r, t: node_json("currencyservice-server", "Getting supported currencies...", t, pod),
        )
    if workload == "paymentservice":
        return spread.every(
            start,
            end,
            40,
            lambda r, t: node_json(
                "paymentservice-charge",
                f"Transaction processed: visa ending {r.randint(1000, 9999)}     Amount: "
                f"USD{r.randint(10, 400)}.{r.randint(10, 99)}",
                t,
                pod,
            ),
        )
    if workload == "recommendationservice":
        return spread.every(
            start,
            end,
            6,
            lambda r, t: python_json(
                "recommendationservice-server",
                f"[Recv ListRecommendations] product_ids={r.sample(PRODUCTS, 5)}",
                t,
            ),
        )
    if workload == "adservice":
        return spread.every(
            start,
            end,
            5,
            lambda r, t: json.dumps(
                {
                    "instant": {"epochSecond": int(t.timestamp()), "nanoOfSecond": r.randint(0, 999999999)},
                    "thread": f"grpc-default-executor-{r.randint(0, 9)}",
                    "level": "INFO",
                    "loggerName": "hipstershop.AdService",
                    "message": f"received ad request (context_words=[{r.choice(AD_WORDS)}])",
                    "endOfBatch": False,
                    "loggerFqcn": "org.apache.logging.log4j.spi.AbstractLogger",
                }
            ),
        )
    if workload == "shippingservice":
        return spread.every(
            start, end, 20, lambda r, t: go_json("[GetQuote] received request", t)
        ) + spread.every(start, end, 20, lambda r, t: go_json("[GetQuote] completed request", t))
    if workload == "emailservice":
        return spread.every(
            start,
            end,
            40,
            lambda r, t: python_json(
                "emailservice-server",
                "A request to send order confirmation email to someone@example.com has been received.",
                t,
            ),
        )
    if workload == "productcatalogservice":
        return []
    if workload == "redis-cart":
        return spread.every(
            start,
            end,
            300,
            lambda r, t: (
                f"1:M {t.strftime('%d %b %Y %H:%M:%S')}.{r.randint(100, 999)} * 100 changes in 300 "
                f"seconds. Saving..."
            ),
        )
    return []


# Responders for respx


def prom_responder(
    answer: Callable[[str, list[datetime]], Series | None], now: datetime
) -> Callable[[Any], Any]:
    import httpx

    def respond(request: Any) -> Any:
        q = parse_qs(urlparse(str(request.url)).query)
        start, end = float(q["start"][0]), float(q["end"][0])
        step = int(q["step"][0].rstrip("s"))
        stamps = [start + k * step for k in range(int((end - start) // step) + 1)]
        times = [datetime.fromtimestamp(s, tz=UTC) for s in stamps]
        result = []
        for labels, values in answer(q["query"][0], times) or []:
            samples = [[s, f"{v:.4f}"] for s, v in zip(stamps, values, strict=True) if v is not None]
            if samples:
                result.append({"metric": labels, "values": samples})
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "matrix", "result": result}}
        )

    return respond


def loki_responder(lines: LinesFn) -> Callable[[Any], Any]:
    import re

    import httpx

    def respond(request: Any) -> Any:
        q = parse_qs(urlparse(str(request.url)).query)
        workload = re.search(r'app="([^"]+)"', q["query"][0]).group(1)  # type: ignore[union-attr]
        start = datetime.fromtimestamp(int(q["start"][0]) / 1e9, tz=UTC)
        end = datetime.fromtimestamp(int(q["end"][0]) / 1e9, tz=UTC)
        found = sorted((at, text) for at, text in lines(workload, start, end) if start <= at <= end)
        values = [[str(int(at.timestamp() * 1e9)), text] for at, text in reversed(found)]
        result = [{"stream": {"app": workload}, "values": values}] if values else []
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "streams", "result": result}}
        )

    return respond
