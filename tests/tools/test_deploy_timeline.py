from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from fake_kube import FakeApps, FakeCore, FakeNetworking, configmap_metadata, deployment, event, owner
from kubernetes.client import (
    V1ConfigMapVolumeSource,
    V1Container,
    V1EnvVar,
    V1LabelSelector,
    V1ObjectMeta,
    V1Pod,
    V1PodCondition,
    V1PodSpec,
    V1PodStatus,
    V1PodTemplateSpec,
    V1ReplicaSet,
    V1ReplicaSetSpec,
    V1ResourceRequirements,
    V1Service,
    V1ServiceSpec,
    V1Volume,
)
from kubernetes.client.exceptions import ApiException

from sherlog.config import Settings
from sherlog.errors import FrameworkError
from sherlog.integrations.github import API
from sherlog.tools import deploy_timeline
from sherlog.tools.deploy_timeline import DeployTimelineArgs, repo_slug
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.kube import Kube
from sherlog.tools.recorder import MemoryRecorder, canonical_json
from sherlog.tools.registry import ToolContext, build_registry

ALERT = datetime(2026, 11, 24, 14, 35, tzinfo=UTC)
NOW = ALERT + timedelta(minutes=5)
OLD_HASH, NEW_HASH = "5b8f7c9d46", "6f8d9c7b54"


def container(image: str, memory: str) -> V1Container:
    return V1Container(
        name="server",
        image=image,
        resources=V1ResourceRequirements(
            limits={"memory": memory, "cpu": "300m"}, requests={"memory": memory}
        ),
    )


def rs(
    deploy: str, template_hash: str, revision: int, created: datetime, image: str, memory: str
) -> V1ReplicaSet:
    labels = {"app": deploy, "pod-template-hash": template_hash}
    return V1ReplicaSet(
        metadata=V1ObjectMeta(
            name=f"{deploy}-{template_hash}",
            namespace="shop",
            uid=f"uid-{deploy}-{template_hash}",
            labels=labels,
            annotations={"deployment.kubernetes.io/revision": str(revision)},
            owner_references=[owner("Deployment", deploy)],
            creation_timestamp=created,
        ),
        spec=V1ReplicaSetSpec(
            selector=V1LabelSelector(match_labels=labels),
            template=V1PodTemplateSpec(
                metadata=V1ObjectMeta(labels=labels), spec=V1PodSpec(containers=[container(image, memory)])
            ),
        ),
    )


def pod(name: str, template_hash: str, ready: bool, node: str = "kind-worker2") -> V1Pod:
    return V1Pod(
        metadata=V1ObjectMeta(
            name=name,
            namespace="shop",
            labels={"app": "cart", "pod-template-hash": template_hash},
            owner_references=[owner("ReplicaSet", f"cart-{template_hash}")],
        ),
        spec=V1PodSpec(containers=[], node_name=node),
        status=V1PodStatus(
            phase="Running", conditions=[V1PodCondition(type="Ready", status="True" if ready else "False")]
        ),
    )


def cluster(
    *, pods: list[V1Pod] | None = None, replicasets=None, configmaps=None, events=None, node_events=None, **kw
):
    cart = deployment("cart")
    cart.spec.template.spec = V1PodSpec(
        containers=[
            V1Container(name="server", image="cart:v2", env=[V1EnvVar(name="R", value="redis:6379")])
        ],
        volumes=[V1Volume(name="cfg", config_map=V1ConfigMapVolumeSource(name="cart-config"))],
    )
    redis = deployment("redis")
    redis.spec.template.spec = V1PodSpec(containers=[V1Container(name="redis", image="redis:7")])
    apps = FakeApps(
        objects={("Deployment", "cart"): cart, ("Deployment", "redis"): redis},
        replicasets=replicasets
        if replicasets is not None
        else [
            rs("cart", OLD_HASH, 1, ALERT - timedelta(days=3), "cart:v1", "64Mi"),
            rs("cart", NEW_HASH, 2, ALERT - timedelta(minutes=20), "cart:v2", "32Mi"),
        ],
    )
    core = FakeCore(
        pods=pods if pods is not None else [pod("cart-6f8d9c7b54-q7xkz", NEW_HASH, False)],
        services=[
            V1Service(metadata=V1ObjectMeta(name="redis"), spec=V1ServiceSpec(selector={"app": "redis"})),
        ],
        configmaps=configmaps or [],
        events=events or [],
        events_in={"default": node_events or []},
        **kw,
    )
    kube = Kube(core, apps, FakeNetworking(), timeout=(5.0, 20.0))
    return ToolContext(settings=Settings(_env_file=None), kube=kube, clock=lambda: NOW), core


async def timeline(ctx: ToolContext, **args) -> dict:
    return await deploy_timeline.handle(
        DeployTimelineArgs(namespace="shop", workload="cart", alert_start=ALERT, **args), ctx
    )


async def test_a_rollout_on_the_failing_workload_ranks_first_with_its_diff():
    ctx, _ = cluster()
    data = await timeline(ctx)
    top = data["changes"][0]
    assert top["id"] == "rollout:cart-6f8d9c7b54"
    assert top["resource"] == "deployment/cart"
    assert top["revision"] == "2"
    assert (top["image_from"], top["image_to"]) == ("cart:v1", "cart:v2")
    assert top["summary"] == (
        "deployment/cart revision 2: image cart:v1 -> cart:v2; limits memory 64Mi -> 32Mi; "
        "requests memory 64Mi -> 32Mi"
    )
    assert top["relation"] == "same_workload"
    assert top["components"] == {"proximity": 0.947, "blast_radius": 1.0, "new_revision": 1.0}
    assert top["score"] == pytest.approx(0.979, abs=0.001)
    assert data["failing_pods"] == 1
    # The first revision is three days old: outside the 24 h lookback.
    assert data["total"] == 1


async def test_a_finished_rollout_is_a_change_even_when_every_pod_is_ready():
    ctx, _ = cluster(pods=[pod("cart-6f8d9c7b54-q7xkz", NEW_HASH, True)])
    [top] = (await timeline(ctx))["changes"]
    assert top["components"]["new_revision"] == 0.5
    assert top["score"] >= 0.5


async def test_failing_pods_only_on_the_old_revision_clear_the_rollout():
    ctx, _ = cluster(
        pods=[pod("cart-5b8f7c9d46-abcde", OLD_HASH, False), pod("cart-6f8d9c7b54-q7xkz", NEW_HASH, True)]
    )
    [top] = (await timeline(ctx))["changes"]
    assert top["components"]["new_revision"] == 0.0


async def test_configmaps_are_dated_by_their_latest_write_and_related_by_mounts():
    ctx, _ = cluster(
        replicasets=[],
        configmaps=[
            configmap_metadata(
                "cart-config",
                created="2026-10-01T00:00:00Z",
                managed=[
                    ("kubectl-client-side-apply", "2026-10-01T00:00:00Z"),
                    ("kubectl-edit", "2026-11-24T14:20:00Z"),
                ],
            ),
            configmap_metadata("other", created="2026-11-24T13:00:00Z"),
            configmap_metadata("stale", created="2026-10-01T00:00:00Z"),
        ],
    )
    changes = (await timeline(ctx))["changes"]
    assert [(c["resource"], c["relation"], c["summary"]) for c in changes] == [
        ("configmap/cart-config", "same_workload", "configmap/cart-config modified by kubectl-edit"),
        ("configmap/other", "same_namespace", "configmap/other created"),
    ]
    assert changes[0]["at"] == "2026-11-24T14:20:00+00:00"


async def test_hpa_scale_and_node_events_become_changes():
    ctx, _ = cluster(
        replicasets=[rs("cart", NEW_HASH, 2, ALERT - timedelta(days=3), "cart:v2", "32Mi")],
        events=[
            event(
                "HorizontalPodAutoscaler",
                "cart",
                "SuccessfulRescale",
                ALERT - timedelta(minutes=10),
                type_="Normal",
                message="New size: 5; reason: cpu resource utilization above target",
            ),
            event(
                "Deployment",
                "cart",
                "ScalingReplicaSet",
                ALERT - timedelta(minutes=9),
                type_="Normal",
                message="Scaled up replica set cart-6f8d9c7b54 from 2 to 5",
            ),
            # Ignored: not a change this tool knows.
            event("Pod", "cart-6f8d9c7b54-q7xkz", "BackOff", ALERT - timedelta(minutes=1)),
        ],
        node_events=[
            event("Node", "kind-worker2", "NodeNotReady", ALERT - timedelta(minutes=30), message="x"),
            event("Node", "kind-worker", "Rebooted", ALERT - timedelta(minutes=30), message="x"),
            event("Node", "kind-worker", "Starting", ALERT - timedelta(minutes=30), message="x"),
        ],
    )
    changes = {c["id"].rsplit(":", 1)[0]: c for c in (await timeline(ctx))["changes"]}
    assert changes["hpa:cart"]["summary"] == "horizontalpodautoscaler/cart rescaled to 5"
    assert changes["hpa:cart"]["relation"] == "same_workload"
    assert changes["scale:cart"]["summary"] == "deployment/cart scaled up to 5"
    # The failing pod runs on kind-worker2.
    assert changes["node:kind-worker2:NodeNotReady"]["relation"] == "direct"
    assert changes["node:kind-worker:Rebooted"]["relation"] == "other"
    assert len(changes) == 4


async def test_scaling_during_a_rollout_is_the_rollout_not_a_scale_change():
    ctx, _ = cluster(
        events=[
            event(
                "Deployment",
                "cart",
                "ScalingReplicaSet",
                ALERT - timedelta(minutes=19),
                type_="Normal",
                message="Scaled up replica set cart-6f8d9c7b54 to 1",
            ),
        ]
    )
    assert [c["kind"] for c in (await timeline(ctx))["changes"]] == ["rollout"]


async def test_unreadable_node_events_are_skipped_not_fatal():
    ctx, _ = cluster(errors_in={"default": ApiException(status=403, reason="Forbidden")})
    data = await timeline(ctx)
    assert data["skipped"] == ["node events: kubernetes API list_namespaced_event failed: 403 Forbidden"]
    assert data["changes"]


async def test_without_a_workload_everything_is_same_namespace():
    ctx, _ = cluster()
    data = await deploy_timeline.handle(DeployTimelineArgs(namespace="shop", alert_start=ALERT), ctx)
    [top] = data["changes"]
    assert (top["relation"], top["components"]["new_revision"]) == ("same_namespace", 0.5)
    assert data["failing_pods"] == 0


async def test_without_an_alert_start_changes_are_scored_against_now():
    ctx, _ = cluster()
    data = await deploy_timeline.handle(DeployTimelineArgs(namespace="shop", workload="cart"), ctx)
    assert data["alert_start"] == NOW.isoformat()


async def test_a_future_alert_start_is_clamped_to_now():
    ctx, _ = cluster()
    later = await deploy_timeline.handle(
        DeployTimelineArgs(namespace="shop", workload="cart", alert_start=NOW + timedelta(hours=1)), ctx
    )
    assert later["alert_start"] == NOW.isoformat()


@respx.mock
async def test_github_deploys_join_the_timeline_and_refusals_are_skipped():
    respx.get(f"{API}/repos/acme/cart/deployments").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 9,
                    "sha": "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
                    "ref": "main",
                    "environment": "prod",
                    "created_at": "2026-11-24T14:12:00Z",
                    "description": "ship it",
                }
            ],
        )
    )
    respx.get(f"{API}/repos/acme/cart/actions/runs").mock(
        return_value=httpx.Response(200, json={"workflow_runs": []})
    )
    respx.get(f"{API}/repos/acme/web/deployments").mock(
        return_value=httpx.Response(429, headers={"retry-after": "60"})
    )
    ctx, _ = cluster(replicasets=[])
    ctx = ToolContext(
        settings=Settings(_env_file=None, github_repos=["acme/cart", "acme/web"]),
        kube=ctx.kube,
        clock=lambda: NOW,
    )
    data = await timeline(ctx)
    [change] = data["changes"]
    assert (change["kind"], change["resource"], change["relation"]) == (
        "github_deploy",
        "github/cart",
        "same_workload",
    )
    assert change["summary"] == "deployment to prod of main at a1b2c3d: ship it"
    assert data["skipped"] == ["github acme/web: HTTP 429 rate limited"]


@pytest.mark.parametrize(("repo", "slug"), [("acme/Cart_Service", "cart-service"), ("acme/___", None)])
def test_repo_slug(repo, slug):
    assert repo_slug(repo) == slug


async def test_an_unknown_workload_is_a_tool_error_and_kubernetes_is_required():
    ctx, _ = cluster()
    gateway = ToolGateway(build_registry(ctx.settings), ["deploy_timeline"], MemoryRecorder(), "inv", ctx=ctx)
    result = await gateway.call("deploy_timeline", {"namespace": "shop", "workload": "nope"})
    assert result.error == "no Deployment, StatefulSet or DaemonSet named nope in namespace shop"
    with pytest.raises(FrameworkError, match="deploy_timeline needs Kubernetes"):
        await deploy_timeline.handle(DeployTimelineArgs(namespace="shop"), ToolContext(settings=ctx.settings))


async def test_a_naive_alert_start_is_refused():
    ctx, _ = cluster()
    gateway = ToolGateway(build_registry(ctx.settings), ["deploy_timeline"], MemoryRecorder(), "inv", ctx=ctx)
    result = await gateway.call(
        "deploy_timeline", {"namespace": "shop", "alert_start": "2026-11-24T14:35:00"}
    )
    assert result.is_error and "alert_start" in result.error


async def test_env_values_and_configmap_data_never_reach_the_output():
    ctx, core = cluster(
        configmaps=[configmap_metadata("cart-config", created="2026-11-24T14:00:00Z")],
    )
    recorder = MemoryRecorder()
    gateway = ToolGateway(
        build_registry(ctx.settings), ["deploy_timeline"], recorder, "inv", ctx=ctx, clock=lambda: NOW
    )
    result = await gateway.call(
        "deploy_timeline", {"namespace": "shop", "workload": "cart", "alert_start": "2026-11-24T14:35:00Z"}
    )
    shown = canonical_json(result.data) + result.digest + canonical_json(recorder.records[0].response)
    assert "redis:6379" not in shown and "6379" not in shown


def test_digest():
    data = {
        "namespace": "shop",
        "workload": "cart",
        "lookback_hours": 24,
        "alert_start": "2026-11-24T14:35:00+00:00",
        "failing_pods": 1,
        "total": 12,
        "truncated": True,
        "skipped": ["github acme/web: HTTP 429 rate limited"],
        "changes": [
            {
                "id": "rollout:cart-6f8d9c7b54",
                "kind": "rollout",
                "at": "2026-11-24T14:15:00+00:00",
                "resource": "deployment/cart",
                "summary": "deployment/cart revision 2: image cart:v1 -> cart:v2",
                "relation": "same_workload",
                "revision": "2",
                "image_from": "cart:v1",
                "image_to": "cart:v2",
                "score": 0.979,
                "components": {"proximity": 0.947, "blast_radius": 1.0, "new_revision": 1.0},
            }
        ],
    }
    assert deploy_timeline.digest(data) == (
        "deploy_timeline namespace=shop workload=cart last 24h before 2026-11-24T14:35:00+00:00: 12 changes, "
        "1 failing pods (top 1)\n"
        "skipped github acme/web: HTTP 429 rate limited\n"
        "score=0.98 rollout deployment/cart at=2026-11-24T14:15:00+00:00 rev=2 prox=0.95 blast=1.00 "
        "newrev=1.00: deployment/cart revision 2: image cart:v1 -> cart:v2"
    )
