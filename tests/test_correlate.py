from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sherlog.correlate import (
    BLAME_SCORE,
    BLAST_RADIUS,
    MAX_RANKED,
    Change,
    PodRevision,
    blameable,
    blast_radius,
    eligibility,
    points_at_workload,
    proximity,
    quantity,
    rank,
    signature,
)
from sherlog.vocab import Category

ALERT = datetime(2026, 11, 24, 14, 35, tzinfo=UTC)
NEW, OLD = "6f8d9c7b54", "5b8f7c9d46"


def change(
    id_: str = "rollout:cart-6f8d9c7b54",
    *,
    kind: str = "rollout",
    ago: timedelta = timedelta(minutes=20),
    relation: str = "same_workload",
    revision_hash: str | None = NEW,
    resource: str = "deployment/cart",
    **extra: Any,
) -> Change:
    return Change(
        id=id_,
        kind=kind,  # type: ignore[arg-type]
        at=ALERT - ago,
        resource=resource,
        summary="code-built",
        relation=relation,  # type: ignore[arg-type]
        revision_hash=revision_hash if kind == "rollout" else None,
        **extra,
    )


def pods(*spec: tuple[str, bool]) -> list[PodRevision]:
    return [PodRevision(h, failing) for h, failing in spec]


@pytest.mark.parametrize(
    ("ago", "expected"),
    [
        (timedelta(0), 1.0),
        (timedelta(hours=6), 0.5),
        (timedelta(hours=18), 0.25),
        # The long tail: a day-old change still scores, just faintly.
        (timedelta(hours=66), 1 / 12),
        (timedelta(minutes=20), 1 / (1 + (20 / 60) / 6)),
    ],
)
def test_proximity_decays_with_a_long_tail(ago, expected):
    assert proximity(ALERT - ago, ALERT) == pytest.approx(expected)


def test_changes_after_the_alert_started_have_no_proximity():
    assert proximity(ALERT + timedelta(seconds=1), ALERT) == 0.0


@pytest.mark.parametrize(
    ("relation", "expected"),
    [
        ("same_workload", 1.0),
        ("upstream", 0.6),
        ("downstream", 0.6),
        ("same_namespace", 0.3),
        ("other", 0.1),
    ],
)
def test_blast_radius_tiers(relation, expected):
    assert blast_radius(change(relation=relation)) == expected
    assert BLAST_RADIUS[relation] == expected


@pytest.mark.parametrize(
    ("running", "expected"),
    [
        # Gandalf's contrast: the fault shows on the new revision and not on the old one still running.
        (pods((NEW, True), (OLD, False)), "contrast_new_only"),
        # Rollout complete, every pod new and failing: nothing to contrast with, so it says nothing.
        (pods((NEW, True), (NEW, True)), "no_contrast"),
        # Failing on both revisions: the fault is not the new revision's.
        (pods((NEW, True), (OLD, True)), "no_contrast"),
        (pods((OLD, True), (NEW, False)), "old_only"),
        (pods((NEW, False), (OLD, False)), "none_failing"),
        ([], "none_failing"),
    ],
)
def test_signature_needs_contrast(running, expected):
    assert signature(change(), running) == expected


def test_signature_does_not_apply_to_anything_else():
    running = pods((NEW, True), (OLD, False))
    assert signature(change(kind="configmap", resource="configmap/cfg"), running) == "n/a"
    assert (
        signature(change(relation="upstream", resource="deployment/redis", revision_hash=OLD), running)
        == "n/a"
    )
    assert signature(change(revision_hash=None), running) == "n/a"


def test_score_is_the_weighted_sum_and_only_contrast_scores_the_full_signature():
    [contrast] = rank([change()], alert_start=ALERT, pods=pods((NEW, True), (OLD, False)))
    p = 1 / (1 + (20 / 60) / 6)
    assert contrast.score == pytest.approx(0.4 * p + 0.3 + 0.3)
    assert contrast.signature == "contrast_new_only"
    assert contrast.components == {"proximity": pytest.approx(p), "blast_radius": 1.0, "new_revision": 1.0}
    [flat] = rank([change()], alert_start=ALERT, pods=pods((NEW, True)))
    assert (flat.signature, flat.components["new_revision"]) == ("no_contrast", 0.5)
    [old] = rank([change()], alert_start=ALERT, pods=pods((OLD, True), (NEW, False)))
    assert old.components["new_revision"] == 0.0


def test_ties_go_to_the_more_recent_change_then_to_the_id():
    earlier = change("hpa:a", kind="hpa", ago=-timedelta(minutes=1), relation="other")
    later = change("hpa:b", kind="hpa", ago=-timedelta(minutes=2), relation="other")
    ranked = rank([earlier, later], alert_start=ALERT)
    assert ranked[0].score == ranked[1].score
    assert [r.change.id for r in ranked] == ["hpa:b", "hpa:a"]
    a, b = change("node:a", kind="node", relation="other"), change("node:b", kind="node", relation="other")
    assert [r.change.id for r in rank([b, a], alert_start=ALERT)] == ["node:a", "node:b"]


def test_empty_input_ranks_nothing():
    assert rank([], alert_start=ALERT) == []


def test_only_the_top_ten_are_kept():
    changes = [change(f"scale:{i:02d}", kind="scale", ago=timedelta(minutes=i + 1)) for i in range(15)]
    assert MAX_RANKED == 10
    assert [r.change.id for r in rank(changes, alert_start=ALERT)] == [f"scale:{i:02d}" for i in range(10)]


def test_naive_times_are_refused():
    with pytest.raises(ValueError, match="timezone"):
        proximity(datetime(2026, 11, 24, 14, 0), ALERT)


# Blame. A row is what deploy_timeline returns for one ranked change.


MEM_DOWN = ({"server": {"limits.memory": "128Mi"}}, {"server": {"limits.memory": "32Mi"}})


def row(
    kind: str = "rollout",
    *,
    score: float = 0.9,
    sig: str = "no_contrast",
    relation: str = "same_workload",
    after: bool = False,
    image: bool = False,
    resources: tuple[dict, dict] | None = None,
    env: list[str] | None = None,
    addresses: list[str] | None = None,
    refs: list[str] | None = None,
    resource: str = "deployment/cart",
) -> dict[str, Any]:
    return {
        "kind": kind,
        "resource": resource,
        "relation": relation,
        "score": score,
        "signature": sig,
        "after_alert_start": after,
        "image_from": "cart:v1" if image else None,
        "image_to": "cart:v2" if image else None,
        "resources_from": resources[0] if resources else None,
        "resources_to": resources[1] if resources else None,
        "env_changed": env,
        "env_addresses_changed": addresses,
        "refs_changed": refs,
    }


@pytest.mark.parametrize(
    ("r", "reason"),
    [
        (row(kind="github_deploy", resource="github/cart", image=True), "not a cluster object"),
        (row(kind="hpa", resource="horizontalpodautoscaler/cart"), "reaction to load, not a cause"),
        (row(kind="scale"), "reaction to load, not a cause"),
        (row(image=True, after=True), "after the alert started"),
        (row(sig="old_only", image=True), "failing pods only on another revision"),
        (row(image=True, score=BLAME_SCORE - 0.01), "rank score below 0.5"),
        (row(kind="node", resource="node/kind-worker", relation="upstream"), "no evidence beyond timing"),
        # A restart (only the restartedAt annotation changed) or any other diff-free rollout.
        (row(), "no evidence beyond timing"),
    ],
)
def test_ineligible_changes_say_why(r, reason):
    assert eligibility(r) == (False, reason)
    assert not any(blameable(r, c) for c in Category)
    assert not points_at_workload(r)


@pytest.mark.parametrize(
    ("r", "reason"),
    [
        (row(sig="contrast_new_only"), "fault only on the new revision"),
        (row(image=True), "image changed"),
        (row(resources=MEM_DOWN), "resources changed"),
        (row(env=["REDIS_ADDR"]), "env changed"),
        (row(refs=["configmap/cart-config"]), "config refs changed"),
        (row(kind="configmap", resource="configmap/cfg"), "read by the failing workload"),
    ],
)
def test_eligible_changes_say_why(r, reason):
    assert eligibility(r) == (True, reason)


CPU_DOWN = ({"server": {"limits.cpu": "500m"}}, {"server": {"limits.cpu": "200m"}})
MEM_UP = ({"server": {"limits.memory": "32Mi"}}, {"server": {"limits.memory": "1Gi"}})
# A limit added where there was none caps the container: a decrease from unlimited.
MEM_ADDED = ({"server": {"limits.memory": "-"}}, {"server": {"limits.memory": "256Mi"}})
MEM_REMOVED = ({"server": {"limits.memory": "256Mi"}}, {"server": {"limits.memory": "-"}})
# Requests reserve capacity for scheduling; only a limit makes a container throttle or be OOM-killed.
MEM_REQUEST_DOWN = ({"server": {"requests.memory": "128Mi"}}, {"server": {"requests.memory": "32Mi"}})
CPU_REQUEST_DOWN = ({"server": {"requests.cpu": "500m"}}, {"server": {"requests.cpu": "100m"}})


@pytest.mark.parametrize(
    ("r", "category", "expected"),
    [
        (row(resources=MEM_DOWN), Category.MEMORY_LIMIT, True),
        (row(resources=MEM_ADDED), Category.MEMORY_LIMIT, True),
        # Raising or removing a limit cannot make memory run out sooner.
        (row(resources=MEM_UP), Category.MEMORY_LIMIT, False),
        (row(resources=MEM_REMOVED), Category.MEMORY_LIMIT, False),
        (row(resources=MEM_REQUEST_DOWN), Category.MEMORY_LIMIT, False),
        (row(resources=CPU_REQUEST_DOWN), Category.CPU_THROTTLING, False),
        # The resource must be the one the category is about.
        (row(resources=MEM_DOWN), Category.CPU_THROTTLING, False),
        (row(resources=CPU_DOWN), Category.CPU_THROTTLING, True),
        (row(resources=CPU_DOWN), Category.MEMORY_LIMIT, False),
        (row(image=True), Category.MEMORY_LIMIT, False),
        (row(image=True), Category.IMAGE_PULL, True),
        (row(resources=MEM_DOWN), Category.IMAGE_PULL, False),
        (row(image=True), Category.APP_CRASH, True),
        (row(image=True), Category.CODE_REGRESSION, True),
        (row(env=["REDIS_ADDR"]), Category.CONFIG_ERROR, True),
        (row(env=["REDIS_ADDR"]), Category.APP_CRASH, True),
        (row(env=["REDIS_ADDR"]), Category.IMAGE_PULL, False),
        (row(refs=["secret/db"]), Category.MISSING_SECRET, True),
        (row(refs=["configmap/cfg"]), Category.CONFIG_ERROR, True),
        (row(refs=["configmap/cfg"]), Category.APP_CRASH, False),
        (row(kind="configmap", resource="configmap/cfg"), Category.CONFIG_ERROR, True),
        (row(kind="configmap", resource="configmap/cfg"), Category.MISSING_SECRET, True),
        (row(kind="configmap", resource="configmap/cfg"), Category.APP_CRASH, False),
        # A ConfigMap the failing workload does not read is not evidence of a config error.
        (
            row(kind="configmap", resource="configmap/cfg", relation="same_namespace"),
            Category.CONFIG_ERROR,
            False,
        ),
        # Something the workload calls fits an upstream failure; its callers and itself do not.
        (
            row(image=True, relation="upstream", resource="deployment/redis"),
            Category.UPSTREAM_DEPENDENCY,
            True,
        ),
        (
            row(image=True, relation="downstream", resource="deployment/frontend"),
            Category.UPSTREAM_DEPENDENCY,
            False,
        ),
        (row(image=True), Category.UPSTREAM_DEPENDENCY, False),
        # Another workload in the namespace: its image change explains nothing about this one.
        (row(image=True, relation="same_namespace", resource="deployment/web"), Category.APP_CRASH, False),
        # Contrast is evidence whatever the category (Gandalf).
        (row(sig="contrast_new_only"), Category.DNS_FAILURE, True),
        (row(image=True), Category.DNS_FAILURE, False),
    ],
)
def test_blame_needs_a_diff_that_fits_the_category_or_contrast(r, category, expected):
    assert blameable(r, category) is expected


@pytest.mark.parametrize(
    ("r", "expected"),
    [
        (row(sig="contrast_new_only"), True),
        # An env var whose old or new value named a Service: the workload may now dial the wrong address.
        (row(env=["REDIS_ADDR"], addresses=["REDIS_ADDR"]), True),
        (row(refs=["configmap/cfg"]), True),
        # A routine env change (LOG_LEVEL) says nothing about where the workload connects.
        (row(env=["LOG_LEVEL"]), False),
        # An edited ConfigMap's contents are unknown (metadata only): a candidate, not evidence against it.
        (row(kind="configmap", resource="configmap/cfg"), False),
        # An ordinary image deploy says nothing about a dependency refusing connections.
        (row(image=True), False),
        (row(resources=MEM_DOWN), False),
        # Not this workload's change.
        (row(env=["X"], addresses=["X"], relation="upstream", resource="deployment/redis"), False),
        # Vetoed or ranked too low.
        (row(env=["X"], addresses=["X"], after=True), False),
        (row(env=["X"], addresses=["X"], score=0.4), False),
    ],
)
def test_only_evidence_against_the_workload_itself_points_at_it(r, expected):
    assert points_at_workload(r) is expected


@pytest.mark.parametrize(
    ("text", "value"),
    [("128Mi", 128 * 2**20), ("1Gi", 2**30), ("500m", 0.5), ("2", 2.0), ("1e3", 1000.0), ("1k", 1000.0)],
)
def test_quantities_parse(text, value):
    assert quantity(text) == pytest.approx(value)


@pytest.mark.parametrize("text", ["-", "", "lots", "12Qi"])
def test_unparseable_quantities_are_none(text):
    assert quantity(text) is None


def test_case_a_a_completed_rollout_that_lowered_the_cpu_limit_fits_throttling():
    # Architect's case A, CPU form: rollout complete (no contrast), ranked 0.83, CPU limit lowered.
    rollout = row(score=0.83, resources=CPU_DOWN)
    assert blameable(rollout, Category.CPU_THROTTLING)
    assert not blameable(row(score=0.83, resources=MEM_DOWN), Category.CPU_THROTTLING)
