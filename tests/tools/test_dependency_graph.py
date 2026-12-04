from datetime import UTC, datetime, timedelta

import pytest
from fake_kube import FakeApps, FakeCore, FakeNetworking, deployment, owner, statefulset
from kubernetes.client import (
    V1ConfigMapEnvSource,
    V1ConfigMapKeySelector,
    V1ConfigMapProjection,
    V1ConfigMapVolumeSource,
    V1Container,
    V1EnvFromSource,
    V1EnvVar,
    V1EnvVarSource,
    V1HTTPIngressPath,
    V1HTTPIngressRuleValue,
    V1Ingress,
    V1IngressBackend,
    V1IngressRule,
    V1IngressServiceBackend,
    V1IngressSpec,
    V1ObjectMeta,
    V1PodSpec,
    V1ProjectedVolumeSource,
    V1Service,
    V1ServiceBackendPort,
    V1ServiceSpec,
    V1Volume,
    V1VolumeProjection,
)

from sherlog.config import Settings
from sherlog.errors import FrameworkError
from sherlog.tools import dependency_graph
from sherlog.tools.dependency_graph import DependencyGraphArgs, configmaps_of, namespace_graph
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.kube import Kube
from sherlog.tools.recorder import MemoryRecorder, canonical_json
from sherlog.tools.registry import ToolContext, build_registry

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
SECRET = "s3cr3tP4ssw0rd-never-shown"


def with_env(obj, *env: V1EnvVar, volumes=None, env_from=None):
    obj.spec.template.spec = V1PodSpec(
        containers=[V1Container(name="server", image="x:1", env=list(env), env_from=env_from)],
        volumes=volumes,
    )
    return obj


def service(name: str, app: str | None) -> V1Service:
    return V1Service(
        metadata=V1ObjectMeta(name=name, namespace="shop"),
        spec=V1ServiceSpec(selector={"app": app} if app else None),
    )


def ingress(name: str, backend: str) -> V1Ingress:
    path = V1HTTPIngressPath(
        path="/",
        path_type="Prefix",
        backend=V1IngressBackend(
            service=V1IngressServiceBackend(name=backend, port=V1ServiceBackendPort(number=80))
        ),
    )
    return V1Ingress(
        metadata=V1ObjectMeta(name=name, namespace="shop"),
        spec=V1IngressSpec(rules=[V1IngressRule(http=V1HTTPIngressRuleValue(paths=[path]))]),
    )


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class CountingApps(FakeApps):
    lists = 0

    def list_namespaced_deployment(self, namespace, *, _request_timeout):
        self.lists += 1
        return super().list_namespaced_deployment(namespace, _request_timeout=_request_timeout)


def shop() -> tuple[ToolContext, CountingApps, Clock]:
    cart = with_env(
        deployment("cart"),
        V1EnvVar(name="REDIS_ADDR", value="redis-cart:6379"),
        V1EnvVar(name="DB_URL", value=f"postgres://admin:{SECRET}@db.shop.svc.cluster.local/orders"),
        # Neither a known Service nor this namespace's: ignored.
        V1EnvVar(name="OTHER", value="payments.billing:8080 unknown-svc:80"),
        # A bare word that happens to be a Service name is not a reference.
        V1EnvVar(name="MODE", value="frontend"),
        V1EnvVar(name="FROM_SECRET", value_from=V1EnvVarSource()),
    )
    cart.metadata.owner_references = [owner("Rollout", "cart-rollout")]
    frontend = with_env(deployment("frontend"), V1EnvVar(name="CART_ADDR", value="http://cart:7070/api"))
    redis = with_env(statefulset("redis-cart"))
    db = with_env(deployment("db"))
    apps = CountingApps(
        objects={
            ("Deployment", "cart"): cart,
            ("Deployment", "frontend"): frontend,
            ("Deployment", "db"): db,
            ("StatefulSet", "redis-cart"): redis,
        }
    )
    core = FakeCore(
        services=[
            service("cart", "cart"),
            service("redis-cart", "redis-cart"),
            service("db", "db"),
            service("frontend", "frontend"),
            # A selector-less Service (manual endpoints) selects nothing.
            service("external", None),
        ]
    )
    networking = FakeNetworking(ingresses=[ingress("web", "frontend"), ingress("api", "cart")])
    clock = Clock()
    kube = Kube(core, apps, networking, timeout=(5.0, 20.0))
    return ToolContext(settings=Settings(_env_file=None), kube=kube, clock=clock), apps, clock


async def test_edges_from_env_selectors_ingresses_and_owners():
    ctx, _, _ = shop()
    data = await dependency_graph.handle(DependencyGraphArgs(namespace="shop", workload="cart"), ctx)
    assert data["kind"] == "Deployment"
    assert data["upstream"] == [
        {"resource": "deployment/db", "via": "env"},
        {"resource": "rollout/cart-rollout", "via": "owner"},
        {"resource": "service/db", "via": "env"},
        {"resource": "service/redis-cart", "via": "env"},
        {"resource": "statefulset/redis-cart", "via": "env"},
    ]
    assert data["downstream"] == [
        {"resource": "deployment/frontend", "via": "env"},
        {"resource": "ingress/api", "via": "ingress"},
        {"resource": "service/cart", "via": "selector"},
    ]


async def test_env_values_never_reach_the_output_or_the_recorder():
    ctx, _, _ = shop()
    tools = build_registry(ctx.settings)
    recorder = MemoryRecorder()
    gateway = ToolGateway(tools, list(tools), recorder, "inv", ctx=ctx, clock=lambda: NOW)
    result = await gateway.call("dependency_graph", {"namespace": "shop", "workload": "cart"})
    assert not result.is_error
    shown = canonical_json(result.data) + result.digest + canonical_json(recorder.records[0].response)
    for fragment in (SECRET, "admin", "postgres://", "6379", "orders", "payments"):
        assert fragment not in shown


async def test_the_namespace_graph_is_cached_for_a_minute():
    ctx, apps, clock = shop()
    args = DependencyGraphArgs(namespace="shop", workload="cart")
    await dependency_graph.handle(args, ctx)
    clock.now += timedelta(seconds=59)
    await dependency_graph.handle(DependencyGraphArgs(namespace="shop", workload="frontend"), ctx)
    assert apps.lists == 1
    clock.now += timedelta(seconds=2)
    await dependency_graph.handle(args, ctx)
    assert apps.lists == 2


async def test_an_unknown_workload_is_a_tool_error():
    ctx, _, _ = shop()
    result = await ToolGateway(
        build_registry(ctx.settings), ["dependency_graph"], MemoryRecorder(), "inv", ctx=ctx
    ).call("dependency_graph", {"namespace": "shop", "workload": "nope"})
    assert result.is_error
    assert result.error == "no Deployment, StatefulSet or DaemonSet named nope in namespace shop"


async def test_needs_kubernetes():
    with pytest.raises(FrameworkError, match="dependency_graph needs Kubernetes"):
        await dependency_graph.handle(
            DependencyGraphArgs(namespace="shop", workload="cart"),
            ToolContext(settings=Settings(_env_file=None)),
        )


async def test_configmaps_referenced_by_a_workload():
    cfg = with_env(
        deployment("checkout"),
        V1EnvVar(
            name="LEVEL",
            value_from=V1EnvVarSource(config_map_key_ref=V1ConfigMapKeySelector(name="levels", key="k")),
        ),
        volumes=[
            V1Volume(name="cfg", config_map=V1ConfigMapVolumeSource(name="checkout-config")),
            V1Volume(
                name="all",
                projected=V1ProjectedVolumeSource(
                    sources=[V1VolumeProjection(config_map=V1ConfigMapProjection(name="shared"))]
                ),
            ),
        ],
        env_from=[V1EnvFromSource(config_map_ref=V1ConfigMapEnvSource(name="env-cfg"))],
    )
    assert configmaps_of(cfg) == frozenset({"checkout-config", "shared", "env-cfg", "levels"})
    kube = Kube(
        FakeCore(), FakeApps(objects={("Deployment", "checkout"): cfg}), FakeNetworking(), timeout=(5, 20)
    )
    graph = await namespace_graph(
        ToolContext(settings=Settings(_env_file=None), kube=kube, clock=lambda: NOW), kube, "shop"
    )
    assert graph.workloads["deployment/checkout"].configmaps == frozenset(
        {"checkout-config", "shared", "env-cfg", "levels"}
    )


def test_digest_lists_both_directions():
    data = {
        "namespace": "shop",
        "workload": "cart",
        "kind": "Deployment",
        "upstream": [{"resource": "service/db", "via": "env"}],
        "downstream": [],
    }
    assert dependency_graph.digest(data) == (
        "dependency_graph Deployment shop/cart: 1 upstream, 0 downstream\n"
        "upstream: service/db (env)\n"
        "downstream: -"
    )


async def test_neighbours_have_a_direction():
    ctx, _, _ = shop()
    graph = await namespace_graph(ctx, ctx.kube, "shop")
    assert graph.neighbours("deployment/cart", "upstream") == frozenset(
        {
            "deployment/db",
            "rollout/cart-rollout",
            "service/db",
            "service/redis-cart",
            "statefulset/redis-cart",
        }
    )
    assert graph.neighbours("deployment/cart", "downstream") == frozenset(
        {"deployment/frontend", "ingress/api", "service/cart"}
    )


def test_secrets_referenced_by_a_workload():
    from kubernetes.client import (
        V1EnvFromSource,
        V1SecretEnvSource,
        V1SecretKeySelector,
        V1SecretProjection,
        V1SecretVolumeSource,
    )

    from sherlog.tools.dependency_graph import secrets_of

    obj = with_env(
        deployment("checkout"),
        V1EnvVar(name="P", value_from=V1EnvVarSource(secret_key_ref=V1SecretKeySelector(name="db", key="p"))),
        volumes=[
            V1Volume(name="tls", secret=V1SecretVolumeSource(secret_name="tls")),
            V1Volume(
                name="all",
                projected=V1ProjectedVolumeSource(
                    sources=[V1VolumeProjection(secret=V1SecretProjection(name="api"))]
                ),
            ),
        ],
        env_from=[V1EnvFromSource(secret_ref=V1SecretEnvSource(name="env-secret"))],
    )
    assert secrets_of(obj) == frozenset({"db", "tls", "api", "env-secret"})
