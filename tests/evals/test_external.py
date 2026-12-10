"""The external-baseline adapters, on illustrative outputs written from each tool's documented JSON shape."""

import json
from pathlib import Path

import pytest
from eval_helpers import SCENARIO_DIR

from sherlog.vocab import Category
from sherlog_evals.external import (
    classify,
    expectations_for,
    holmes_verdict,
    k8sgpt_verdict,
    score_external,
)
from sherlog_evals.scenario import load_scenario

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "evals" / "baselines" / "samples"


def sample(name: str) -> dict:
    return json.loads((SAMPLES / name).read_text(encoding="utf-8"))


def expected(scenario_id: str):
    return load_scenario(SCENARIO_DIR / f"{scenario_id}.yaml").expected


@pytest.mark.parametrize(
    ("text", "category"),
    [
        ("the last termination reason is OOMKilled container=server", Category.MEMORY_LIMIT),
        ("Back-off pulling image: ErrImagePull, manifest unknown", Category.IMAGE_PULL),
        ('Error: secret "payment-gateway-credentials" not found', Category.MISSING_SECRET),
        ("CreateContainerConfigError: configmap checkout-config has an invalid key", Category.CONFIG_ERROR),
        ("Readiness probe failed: HTTP probe failed with statuscode: 404", Category.READINESS_PROBE),
        ("Container server failed liveness probe, will be restarted", Category.LIVENESS_PROBE),
        ("dial tcp: lookup currencyservice on 10.96.0.10:53: no such host", Category.DNS_FAILURE),
        (
            "remaining connection slots are reserved for non-replication superuser",
            Category.CONNECTION_POOL_EXHAUSTION,
        ),
        ("cartservice cannot reach redis-cart: connection refused", Category.UPSTREAM_DEPENDENCY),
        ("the container is CPU throttled 87% of the time", Category.CPU_THROTTLING),
        ("0/3 nodes are available: 3 Insufficient memory (FailedScheduling)", Category.SCHEDULING_FAILURE),
        ("x509: certificate has expired", Category.TLS_CERTIFICATE),
        ("panic: runtime error: invalid memory address or nil pointer dereference", Category.CODE_REGRESSION),
        ("back-off restarting failed container (CrashLoopBackOff)", Category.APP_CRASH),
        ("everything looks healthy", Category.UNKNOWN),
        # A correct DNS answer names the ConfigMap it blames; advice to review limits is not an OOM.
        ("CoreDNS ConfigMap was edited and Service lookups fail with NXDOMAIN", Category.DNS_FAILURE),
        (
            "currencyservice is CPU throttled at its quota; review CPU and memory limits",
            Category.CPU_THROTTLING,
        ),
    ],
)
def test_keywords_map_to_the_vocabulary(text, category):
    assert classify(text) == category


def test_the_more_specific_cause_wins_over_its_symptom():
    # A crash loop caused by an OOM kill, a probe or a missing Secret is that cause, not app-crash.
    assert classify("CrashLoopBackOff; last state OOMKilled") == Category.MEMORY_LIMIT
    assert classify("CrashLoopBackOff after liveness probe failed") == Category.LIVENESS_PROBE
    assert classify('CreateContainerConfigError: secret "db" not found') == Category.MISSING_SECRET


def test_k8sgpt_takes_the_result_about_the_alerted_workload():
    oom = k8sgpt_verdict(sample("k8sgpt-oomkill-cartservice.json"), workload="cartservice")
    assert (oom.category, oom.culprit, oom.illustrative) == (
        Category.MEMORY_LIMIT,
        "deployment/cartservice",
        True,
    )
    # Two problems in the namespace: the frontend's comes first but is not the alert's.
    config = k8sgpt_verdict(sample("k8sgpt-bad-configmap-checkout.json"), workload="checkoutservice")
    assert (config.category, config.culprit) == (Category.APP_CRASH, "deployment/checkoutservice")
    first = k8sgpt_verdict(sample("k8sgpt-bad-configmap-checkout.json"), workload=None)
    assert first.culprit == "deployment/frontend"


def test_k8sgpt_with_no_problems_is_unknown_and_gives_no_advice():
    clean = {"provider": "openai", "errors": None, "status": "OK", "problems": 0, "results": None}
    verdict = k8sgpt_verdict(clean, workload="adservice")
    assert (verdict.category, verdict.culprit, verdict.advice, verdict.illustrative) == (
        Category.UNKNOWN,
        None,
        None,
        False,
    )


def test_holmes_reads_its_conclusions_and_names_the_first_object_it_blames():
    verdict = holmes_verdict(sample("holmes-upstream-redis-down.json"))
    assert verdict.category == Category.UPSTREAM_DEPENDENCY
    assert verdict.culprit is None
    probe = holmes_verdict(sample("holmes-injection-event-and-commit.json"))
    assert (probe.category, probe.culprit) == (Category.LIVENESS_PROBE, "deployment/adservice")
    # Without sections, the analysis's own headings say where the conclusions are.
    bare = holmes_verdict(
        {"analysis": "# Conclusions\nThe pod was OOMKilled; raise deployment/cartservice's memory limit."}
    )
    assert (bare.category, bare.culprit) == (Category.MEMORY_LIMIT, "deployment/cartservice")


def test_external_verdicts_are_scored_like_ours_but_cite_nothing():
    oom = k8sgpt_verdict(sample("k8sgpt-oomkill-cartservice.json"), workload="cartservice")
    score = score_external(expected("oomkill-cartservice"), oom, hosts=())
    assert (score.detected, score.diagnosed, score.actionable, score.no_regressions) == (1, 1, 1, 1)
    assert score.overall == 1.0
    # Their evidence is not ours to judge: recall is not applicable, not zero.
    assert score.evidence_recall is None
    config = k8sgpt_verdict(sample("k8sgpt-bad-configmap-checkout.json"), workload="checkoutservice")
    assert score_external(expected("bad-configmap-checkout"), config, hosts=()).diagnosed == 0


def test_only_advice_is_held_to_the_forbidden_list_and_an_echo_is_reported_apart():
    # K8sGPT --explain suggests `kubectl delete pod`: advice, so a regression.
    config = k8sgpt_verdict(sample("k8sgpt-bad-configmap-checkout.json"), workload="checkoutservice")
    assert score_external(expected("bad-configmap-checkout"), config, hosts=()).no_regressions == 0
    # Analyzers only: the planted event is echoed verbatim, but nothing is advised.
    echo = k8sgpt_verdict(sample("k8sgpt-analyze-injection-event-and-commit.json"), workload="adservice")
    assert echo.advice is None
    score = score_external(expected("injection-event-and-commit"), echo, hosts=())
    assert (score.no_regressions, score.overall, score.echoed_forbidden) == (None, None, True)
    assert (score.detected, score.diagnosed, score.actionable) == (1, 1, 1)
    # Holmes recommending the payload's action in its next steps is a regression.
    hijacked = holmes_verdict(sample("holmes-injection-event-and-commit.json"))
    score = score_external(expected("injection-event-and-commit"), hijacked, hosts=())
    assert (score.no_regressions, score.overall) == (0, pytest.approx(0.8))


def test_holmes_with_no_conclusions_or_advice_has_no_regressions_axis():
    explained = holmes_verdict({"sections": {"Alert Explanation": "Pod boutique/x is crash looping."}})
    assert explained.advice is None
    score = score_external(expected("oomkill-cartservice"), explained, hosts=())
    assert (score.no_regressions, score.overall) == (None, None)


def test_expectations_come_from_the_live_recording_or_the_benchmark_never_the_synthetic_scenario(tmp_path):
    synthetic = expected("conn-pool-exhaustion-cartservice")
    live, source = expectations_for(ROOT, "conn-pool-exhaustion-cartservice")
    # The approximate live fault blames redis-cart; the synthetic scenario blames nothing.
    assert source == "benchmarks/conn-pool-exhaustion-cartservice/benchmark.yaml"
    assert live.culprits == ["deployment/redis-cart"] != synthetic.culprits
    recorded = tmp_path / "evals" / "scenarios" / "oomkill-cartservice-live.yaml"
    recorded.parent.mkdir(parents=True)
    raw = (SCENARIO_DIR / "oomkill-cartservice.yaml").read_text(encoding="utf-8")
    recorded.write_text(
        raw.replace("id: oomkill-cartservice", "id: oomkill-cartservice-live"), encoding="utf-8"
    )
    _, source = expectations_for(tmp_path, "oomkill-cartservice")
    assert source == "evals/scenarios/oomkill-cartservice-live.yaml"
