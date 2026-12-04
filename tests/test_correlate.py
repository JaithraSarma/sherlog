from datetime import UTC, datetime, timedelta

import pytest

from sherlog.correlate import (
    BLAST_RADIUS,
    MAX_RANKED,
    Change,
    blast_radius,
    new_revision_signature,
    proximity,
    rank,
)

ALERT = datetime(2026, 11, 24, 14, 35, tzinfo=UTC)


def change(
    id_: str = "rollout:cart-6f8d9c7b54",
    *,
    kind: str = "rollout",
    ago: timedelta = timedelta(minutes=20),
    relation: str = "same_workload",
    revision_hash: str | None = "6f8d9c7b54",
    resource: str = "deployment/cart",
) -> Change:
    return Change(
        id=id_,
        kind=kind,  # type: ignore[arg-type]
        at=ALERT - ago,
        resource=resource,
        summary="code-built",
        relation=relation,  # type: ignore[arg-type]
        revision_hash=revision_hash if kind == "rollout" else None,
    )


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
    assert proximity(ALERT + timedelta(hours=2), ALERT) == 0.0


@pytest.mark.parametrize(
    ("relation", "expected"),
    [("same_workload", 1.0), ("direct", 0.6), ("same_namespace", 0.3), ("other", 0.1)],
)
def test_blast_radius_tiers(relation, expected):
    assert blast_radius(change(relation=relation)) == expected
    assert BLAST_RADIUS[relation] == expected


@pytest.mark.parametrize(
    ("failing", "expected"),
    [
        (["6f8d9c7b54", "6f8d9c7b54"], 1.0),
        (["6f8d9c7b54", "5b8f7c9d46"], 0.5),
        (["5b8f7c9d46"], 0.0),
        ([], 0.5),
    ],
)
def test_new_revision_signature_for_the_workloads_own_rollout(failing, expected):
    assert new_revision_signature(change(), failing) == expected


def test_new_revision_signature_is_neutral_for_anything_else():
    failing = ["6f8d9c7b54"]
    assert new_revision_signature(change(kind="configmap", resource="configmap/cfg"), failing) == 0.5
    # Another workload's rollout: the failing pods are not its pods, so they say nothing about it.
    other = change(relation="direct", resource="deployment/redis", revision_hash="5b8f7c9d46")
    assert new_revision_signature(other, failing) == 0.5
    # A rollout whose pods carry no hash cannot be matched.
    assert new_revision_signature(change(revision_hash=None), failing) == 0.5


def test_score_is_the_weighted_sum():
    [ranked] = rank([change()], alert_start=ALERT, failing_hashes=["6f8d9c7b54"])
    p = 1 / (1 + (20 / 60) / 6)
    assert ranked.score == pytest.approx(0.4 * p + 0.3 * 1.0 + 0.3 * 1.0)
    assert ranked.components == {
        "proximity": pytest.approx(p),
        "blast_radius": 1.0,
        "new_revision": 1.0,
    }
    assert ranked.change.id == "rollout:cart-6f8d9c7b54"


def test_a_fault_on_the_old_revision_outranks_nothing():
    # The same rollout, but only old-revision pods fail: it drops below a nearby config change.
    rollout = change(ago=timedelta(minutes=30))
    config = change("configmap:cfg", kind="configmap", resource="configmap/cfg", ago=timedelta(minutes=30))
    ranked = rank([rollout, config], alert_start=ALERT, failing_hashes=["5b8f7c9d46"])
    assert [r.change.id for r in ranked] == ["configmap:cfg", "rollout:cart-6f8d9c7b54"]


def test_ties_go_to_the_more_recent_change():
    # Both after the alert started: no proximity, identical components, so the scores tie exactly.
    earlier = change("hpa:a", kind="hpa", ago=-timedelta(minutes=1), relation="other")
    later = change("hpa:b", kind="hpa", ago=-timedelta(minutes=2), relation="other")
    ranked = rank([earlier, later], alert_start=ALERT)
    assert ranked[0].score == ranked[1].score
    assert [r.change.id for r in ranked] == ["hpa:b", "hpa:a"]


def test_exact_ties_are_ordered_by_id_for_determinism():
    a = change("node:a", kind="node", relation="other")
    b = change("node:b", kind="node", relation="other")
    assert [r.change.id for r in rank([b, a], alert_start=ALERT)] == ["node:a", "node:b"]


def test_empty_input_ranks_nothing():
    assert rank([], alert_start=ALERT) == []


def test_only_the_top_ten_are_kept():
    changes = [change(f"scale:{i:02d}", kind="scale", ago=timedelta(minutes=i + 1)) for i in range(15)]
    ranked = rank(changes, alert_start=ALERT)
    assert MAX_RANKED == 10
    assert [r.change.id for r in ranked] == [f"scale:{i:02d}" for i in range(10)]


def test_a_change_after_the_alert_ranks_below_one_before_it():
    before = change("rollout:a", ago=timedelta(hours=5))
    after = change("rollout:b", ago=-timedelta(minutes=5))
    assert [r.change.id for r in rank([after, before], alert_start=ALERT)] == ["rollout:a", "rollout:b"]


def test_naive_times_are_refused():
    with pytest.raises(ValueError, match="timezone"):
        proximity(datetime(2026, 11, 24, 14, 0), ALERT)
