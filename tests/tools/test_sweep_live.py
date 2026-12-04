"""The baseline's live path: the first sweep through the gateway the worker builds, with no triage model."""

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import respx
from fake_kube import FakeApps, FakeCore, FakeNetworking, deployment
from kubernetes.client import V1Container, V1PodSpec

from sherlog.baseline import diagnose
from sherlog.config import Settings
from sherlog.integrations.alertmanager import Alert
from sherlog.store.queue import Job
from sherlog.sweep import first_sweep
from sherlog.tools.kube import Kube
from sherlog.tools.recorder import MemoryRecorder
from sherlog.verdict import FindingsLedger
from sherlog.vocab import Category
from sherlog.worker import live_gateway_factory

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
LOKI = "http://loki.monitoring:3100"


def loki_answer(request: httpx.Request) -> httpx.Response:
    incident = int(request.url.params["end"]) == int(NOW.timestamp()) * 10**9
    window_end = NOW if incident else NOW - timedelta(hours=24)
    lines = []
    for i in range(10):
        at = window_end - timedelta(minutes=10) + timedelta(seconds=30 * i)
        text = (
            f"lookup redis-cart on 10.96.0.10:53: no such host try={i}" if incident else f"GET /cart {i} ok"
        )
        lines.append([str(int(at.timestamp()) * 10**9), text])
    body = {
        "status": "success",
        "data": {"resultType": "streams", "result": [{"stream": {}, "values": lines}]},
    }
    return httpx.Response(200, json=body)


@respx.mock
async def test_worker_baseline_sweep_reads_logs_without_a_triage_model():
    respx.get(f"{LOKI}/loki/api/v1/query_range").mock(side_effect=loki_answer)
    settings = Settings(_env_file=None, loki_url=LOKI)
    cart = deployment("cart")
    cart.spec.template.spec = V1PodSpec(containers=[V1Container(name="server", image="cart:v1")])
    kube = Kube(
        FakeCore(), FakeApps(objects={("Deployment", "cart"): cart}), FakeNetworking(), timeout=(5.0, 20.0)
    )
    job = Job(id=uuid.uuid4(), lease_id=uuid.uuid4(), attempts=1, max_attempts=3, alerts=[], checkpoint=None)
    gateway = live_gateway_factory(settings, kube)(job, MemoryRecorder(), 1)
    assert gateway.ctx is not None and gateway.ctx.triage_llm is None
    # The handlers read the context's clock; pin it so the windows line up with the fake Loki.
    gateway.ctx = replace(gateway.ctx, clock=lambda: NOW)

    alert = Alert.model_validate(
        {
            "status": "firing",
            "labels": {"namespace": "shop", "deployment": "cart"},
            "startsAt": NOW.isoformat(),
        }
    )
    results = await first_sweep(gateway, alert)
    assert [(r.tool, r.is_error) for r in results] == [
        ("kube_events", False),
        ("kube_describe", False),
        ("loki_query", False),
        ("deploy_timeline", False),
    ]
    assert results[3].data["changes"] == []
    templates = results[2].data["templates"]
    assert templates and {t["labelled_by"] for t in templates} == {"heuristic"}
    verdict = diagnose(results, FindingsLedger())
    assert verdict.primary_category == Category.DNS_FAILURE
