import json
import threading
import time
import traceback

import anyio
import pytest
import urllib3
from fake_kube import (
    FakeApps,
    FakeCore,
    FakeNetworking,
    RawResponse,
    configmap_metadata,
    daemonset,
    deployment,
    pod,
    replicaset,
    statefulset,
)
from kubernetes.client.exceptions import ApiException
from pydantic import TypeAdapter, ValidationError

from sherlog.config import Settings
from sherlog.errors import FrameworkError, ToolError
from sherlog.k8s_names import Namespace, ObjectName
from sherlog.tools import kube
from sherlog.tools.kube import Kube, Workload


def make_kube(objects=(), replicasets=(), pods=()) -> tuple[Kube, FakeCore, FakeApps]:
    core = FakeCore(pods=list(pods))
    apps = FakeApps(
        objects={(type(o).__name__.removeprefix("V1"), o.metadata.name): o for o in objects},
        replicasets=list(replicasets),
    )
    return Kube(core, apps, timeout=(5.0, 20.0)), core, apps


async def test_resolves_a_deployment_to_its_replicasets_and_pods():
    k, core, _ = make_kube(
        objects=[deployment("cart")],
        replicasets=[
            replicaset("cart-5d4f7b8c9", "cart"),
            replicaset("cart-6b8d9f7c4", "cart"),
            # Same labels, different owner: selectors overlap, ownership decides.
            replicaset("cart-canary-7c9f8b6d5", "cart-canary", app="cart"),
        ],
        pods=[
            pod("cart-5d4f7b8c9-x2kqz", "ReplicaSet", "cart-5d4f7b8c9", "cart"),
            pod("cart-canary-7c9f8b6d5-b4n7w", "ReplicaSet", "cart-canary-7c9f8b6d5", "cart"),
        ],
    )
    workload = await k.resolve_workload("shop", "cart")
    assert workload == Workload(
        kind="Deployment",
        name="cart",
        replicasets=frozenset({"cart-5d4f7b8c9", "cart-6b8d9f7c4"}),
        pods=frozenset({"cart-5d4f7b8c9-x2kqz"}),
    )
    assert core.selectors == ["app=cart"]


async def test_resolves_statefulsets_and_daemonsets_to_their_pods():
    k, _, _ = make_kube(
        objects=[statefulset("redis"), daemonset("agent")],
        pods=[
            pod("redis-0", "StatefulSet", "redis", "redis"),
            pod("agent-b4n7w", "DaemonSet", "agent", "agent"),
        ],
    )
    redis = await k.resolve_workload("shop", "redis")
    agent = await k.resolve_workload("shop", "agent")
    assert (redis.kind, redis.pods) == ("StatefulSet", frozenset({"redis-0"}))
    assert (agent.kind, agent.pods) == ("DaemonSet", frozenset({"agent-b4n7w"}))


async def test_unknown_workload_is_a_tool_error():
    k, _, _ = make_kube()
    with pytest.raises(
        ToolError, match="no Deployment, StatefulSet or DaemonSet named ghost in namespace shop"
    ):
        await k.resolve_workload("shop", "ghost")


async def test_read_workload_of_a_given_kind_or_the_first_found():
    k, _, _ = make_kube(objects=[statefulset("redis"), deployment("redis-proxy")])
    kind, obj = await k.read_workload("shop", "redis")
    assert (kind, obj.metadata.name) == ("StatefulSet", "redis")
    assert (await k.read_workload("shop", "redis", kind="StatefulSet"))[0] == "StatefulSet"
    with pytest.raises(ToolError, match="no Deployment named redis in namespace shop"):
        await k.read_workload("shop", "redis", kind="Deployment")


async def test_owned_returns_the_objects_not_just_names():
    rs = replicaset("cart-5d4f7b8c9", "cart")
    owned_pod = pod("cart-5d4f7b8c9-x2kqz", "ReplicaSet", "cart-5d4f7b8c9", "cart")
    k, _, _ = make_kube(objects=[deployment("cart")], replicasets=[rs], pods=[owned_pod])
    kind, obj = await k.read_workload("shop", "cart")
    assert await k.owned(kind, obj, "shop") == ([rs], [owned_pod])


async def test_read_pod():
    p = pod("cart-0", "StatefulSet", "cart", "cart")
    k, _, _ = make_kube(pods=[p])
    assert await k.read_pod("shop", "cart-0") is p
    with pytest.raises(ToolError, match="no Pod named ghost-0 in namespace shop"):
        await k.read_pod("shop", "ghost-0")


async def test_selector_without_match_labels_lists_everything_and_relies_on_ownership():
    d = deployment("cart")
    d.spec.selector.match_labels = None
    k, core, _ = make_kube(objects=[d], replicasets=[replicaset("cart-5d4f7b8c9", "cart")])
    await k.resolve_workload("shop", "cart")
    assert core.selectors == [None]


@pytest.mark.parametrize(
    ("kind", "name", "covered"),
    [
        ("Deployment", "cart", True),
        ("Deployment", "cart-canary", False),
        ("ReplicaSet", "cart-5d4f7b8c9", True),
        ("ReplicaSet", "cart-canary-7c9f8b6d5", False),
        ("Pod", "cart-5d4f7b8c9-x2kqz", True),
        # Pods deleted since (replaced after crashing, failed rollouts) still carry the incident's events.
        ("Pod", "cart-5d4f7b8c9-zzzzz", True),
        ("Pod", "cart-5d4f7b8c9-aaaaa", False),
        ("Pod", "cart-canary-7c9f8b6d5-b4n7w", False),
        ("Service", "cart", False),
    ],
)
def test_deployment_coverage(kind, name, covered):
    workload = Workload(
        "Deployment", "cart", frozenset({"cart-5d4f7b8c9"}), frozenset({"cart-5d4f7b8c9-x2kqz"})
    )
    assert workload.covers(kind, name) is covered


@pytest.mark.parametrize(
    ("workload", "name", "covered"),
    [
        (Workload("StatefulSet", "redis", frozenset(), frozenset()), "redis-3", True),
        (Workload("StatefulSet", "redis", frozenset(), frozenset()), "redis-x", False),
        (Workload("StatefulSet", "redis", frozenset(), frozenset()), "redis-cart-0", False),
        (Workload("DaemonSet", "agent", frozenset(), frozenset()), "agent-b4n7w", True),
        (Workload("DaemonSet", "agent", frozenset(), frozenset()), "agent-0", False),
    ],
)
def test_statefulset_and_daemonset_pod_names(workload, name, covered):
    assert workload.covers("Pod", name) is covered


async def test_lists_events():
    k, core, _ = make_kube()
    core.events = ["e1"]
    assert await k.list_events("shop") == ["e1"]


async def test_forbidden_is_a_tool_error_the_model_can_see():
    k, core, _ = make_kube()
    core.error = ApiException(status=403, reason="Forbidden")
    with pytest.raises(ToolError, match="403 Forbidden"):
        await k.list_events("shop")


async def test_other_api_failures_are_framework_errors():
    k, _, apps = make_kube()
    apps.error = ApiException(status=500, reason="Internal Server Error")
    with pytest.raises(FrameworkError, match="500 Internal Server Error"):
        await k.resolve_workload("shop", "cart")


async def test_cancelling_a_call_does_not_wait_for_the_blocked_thread():
    release = threading.Event()

    class BlockingCore(FakeCore):
        def list_namespaced_event(self, namespace, *, _request_timeout):
            release.wait(timeout=10)
            return super().list_namespaced_event(namespace, _request_timeout=_request_timeout)

    k = Kube(BlockingCore(), FakeApps(), timeout=(5.0, 20.0))
    started = time.monotonic()
    try:
        with anyio.move_on_after(0.2) as scope:
            await k.list_events("shop")
        assert scope.cancelled_caught
        assert time.monotonic() - started < 2
    finally:
        # Lets the abandoned thread finish instead of lingering until its own timeout.
        release.set()


def test_from_environment_prefers_in_cluster_config(monkeypatch):
    calls = []
    monkeypatch.setattr(kube.config, "load_incluster_config", lambda: calls.append("incluster"))
    monkeypatch.setattr(kube.config, "load_kube_config", lambda: calls.append("kubeconfig"))
    k = Kube.from_environment(Settings(_env_file=None, k8s_connect_timeout_s=2, k8s_read_timeout_s=9))
    assert isinstance(k, Kube)
    assert k.timeout == (2, 9)
    assert calls == ["incluster"]


def test_from_environment_falls_back_to_kubeconfig(monkeypatch):
    calls = []

    def not_in_cluster():
        raise kube.config.ConfigException("not in a pod")

    monkeypatch.setattr(kube.config, "load_incluster_config", not_in_cluster)
    monkeypatch.setattr(kube.config, "load_kube_config", lambda: calls.append("kubeconfig"))
    k = Kube.from_environment(Settings(_env_file=None))
    assert k.timeout == (5, 20)
    assert calls == ["kubeconfig"]


@pytest.mark.parametrize("value", ["shop", "a", "kube-system", "a1-b2"])
def test_namespace_accepts_dns_labels(value):
    assert TypeAdapter(Namespace).validate_python(value) == value


@pytest.mark.parametrize("value", ["", "Shop", "-shop", "shop-", "a.b", "a" * 64, "shop\n", "../etc"])
def test_namespace_rejects_everything_else(value):
    with pytest.raises(ValidationError):
        TypeAdapter(Namespace).validate_python(value)


@pytest.mark.parametrize("value", ["cart", "cart.v2", "a" * 253])
def test_object_name_accepts_dns_subdomains(value):
    assert TypeAdapter(ObjectName).validate_python(value) == value


@pytest.mark.parametrize("value", ["", "Cart", "cart..v2", ".cart", "a" * 254, "cart/x", "cart service"])
def test_object_name_rejects_everything_else(value):
    with pytest.raises(ValidationError):
        TypeAdapter(ObjectName).validate_python(value)


async def test_every_api_call_carries_the_timeout():
    k, core, apps = make_kube(
        objects=[deployment("cart")], replicasets=[replicaset("cart-5d4f7b8c9", "cart")]
    )
    await k.list_events("shop")
    await k.resolve_workload("shop", "cart")
    assert core.timeouts and apps.timeouts
    assert set(core.timeouts + apps.timeouts) == {(5.0, 20.0)}


@pytest.mark.parametrize(
    "error",
    [
        urllib3.exceptions.ReadTimeoutError(None, "https://10.0.0.1:6443/api/v1/x", "read timed out"),
        urllib3.exceptions.MaxRetryError(None, "https://10.0.0.1:6443/api/v1/x"),
        ConnectionRefusedError("connection refused"),
        # The client wraps TLS failures as status 0 with the URL in `reason`.
        ApiException(status=0, reason="SSLError https://10.0.0.1:6443/api/v1/x"),
    ],
)
async def test_transport_failures_are_framework_errors_without_urls(error):
    k, core, _ = make_kube()
    core.error = error
    with pytest.raises(FrameworkError, match="list_namespaced_event") as raised:
        await k.list_events("shop")
    assert "10.0.0.1" not in "".join(traceback.format_exception(raised.value))


@pytest.mark.parametrize(("status", "expected"), [(403, ToolError), (500, FrameworkError)])
async def test_wrapped_errors_do_not_chain_the_response_body(status, expected):
    k, core, _ = make_kube()
    core.error = ApiException(status=status, reason="Nope", body='{"message":"BODY-SECRET"}')
    with pytest.raises(expected) as raised:
        await k.list_events("shop")
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert "BODY-SECRET" not in "".join(traceback.format_exception(raised.value))


async def test_configmaps_are_listed_as_metadata_only():
    k, core, _ = make_kube()
    core.configmaps = [
        configmap_metadata(
            "cfg", created="2026-11-20T10:00:00Z", managed=[("kubectl-edit", "2026-11-24T14:10:00Z")]
        )
    ]
    [item] = await k.list_configmap_metadata("shop")
    assert item["metadata"]["name"] == "cfg"
    assert "data" not in item
    assert core.timeouts == [(5.0, 20.0)]


async def test_a_refused_configmap_list_is_a_tool_error():
    class Refusing(FakeCore):
        def list_namespaced_config_map(self, namespace, **kwargs):
            raise ApiException(status=403, reason="Forbidden")

    k = Kube(Refusing(), FakeApps(), timeout=(5.0, 20.0))
    with pytest.raises(ToolError, match="list_namespaced_config_map failed: 403"):
        await k.list_configmap_metadata("shop")


async def test_an_unreadable_configmap_list_is_a_framework_error():
    class Garbled(FakeCore):
        def list_namespaced_config_map(self, namespace, **kwargs):
            return RawResponse(b"<html>")

    k = Kube(Garbled(), FakeApps(), timeout=(5.0, 20.0))
    with pytest.raises(FrameworkError, match="unexpected ConfigMap metadata list"):
        await k.list_configmap_metadata("shop")


async def test_lists_workloads_of_every_kind():
    k, _, _ = make_kube(objects=[deployment("cart"), statefulset("redis"), daemonset("agent")])
    listed = await k.list_workloads("shop")
    assert [(kind, obj.metadata.name) for kind, obj in listed] == [
        ("Deployment", "cart"),
        ("StatefulSet", "redis"),
        ("DaemonSet", "agent"),
    ]


async def test_lists_services_replicasets_and_ingresses():
    networking = FakeNetworking(ingresses=["ing"])
    core = FakeCore(services=["svc"])
    apps = FakeApps(replicasets=[replicaset("cart-5d4f7b8c9", "cart")])
    k = Kube(core, apps, networking, timeout=(5.0, 20.0))
    assert await k.list_services("shop") == ["svc"]
    assert await k.list_ingresses("shop") == ["ing"]
    assert [rs.metadata.name for rs in await k.list_replicasets("shop")] == ["cart-5d4f7b8c9"]
    assert networking.timeouts == [(5.0, 20.0)]


async def test_ingresses_need_the_networking_api():
    k, _, _ = make_kube()
    with pytest.raises(FrameworkError, match="networking"):
        await k.list_ingresses("shop")


async def test_a_full_configmap_list_is_refused_rather_than_read():
    # An API server that ignored the metadata-only Accept header would send every ConfigMap's data.
    class Full(FakeCore):
        def list_namespaced_config_map(self, namespace, **kwargs):
            body = {"kind": "ConfigMapList", "items": [{"metadata": {"name": "c"}, "data": {"k": "v"}}]}
            return RawResponse(json.dumps(body).encode())

    k = Kube(Full(), FakeApps(), timeout=(5.0, 20.0))
    with pytest.raises(FrameworkError, match="unexpected ConfigMap metadata list"):
        await k.list_configmap_metadata("shop")


def test_from_environment_with_a_context_reads_only_that_kubeconfig_context(monkeypatch):
    calls = []
    monkeypatch.setattr(kube.config, "load_incluster_config", lambda: calls.append("incluster"))
    monkeypatch.setattr(kube.config, "load_kube_config", lambda context=None: calls.append(context))
    Kube.from_environment(Settings(_env_file=None), context="kind-sherlog")
    # A named context is never swapped for whatever cluster the process happens to run in.
    assert calls == ["kind-sherlog"]
