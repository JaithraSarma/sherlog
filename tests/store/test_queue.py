import asyncio
import uuid
from datetime import UTC, datetime

import pytest

from sherlog.integrations.alertmanager import Alert
from sherlog.store.queue import Completion, EnqueueOutcome, Queue, dedup_key


def alert(namespace: str | None = "shop", pod: str | None = "cart-6f8d9c7b54-q7xkz", **annotations) -> Alert:
    labels = {"alertname": "KubePodCrashLooping"}
    if namespace is not None:
        labels["namespace"] = namespace
    if pod is not None:
        labels["pod"] = pod
    return Alert.model_validate(
        {
            "status": "firing",
            "labels": labels,
            "annotations": annotations,
            "startsAt": datetime(2026, 12, 1, 12, 0, tzinfo=UTC).isoformat(),
        }
    )


COMPLETION = Completion(
    verdict={"primary_category": "memory-limit"},
    ledger={"next_id": 2, "findings": []},
    stopped_by="baseline",
    provider=None,
    tokens=0,
    tool_calls=1,
)


# --- dedup_key (no database) ---


def test_dedup_key_is_namespace_and_workload():
    assert dedup_key(alert()) == "shop|cart"


def test_dedup_key_falls_back_to_alertname_without_a_workload():
    assert dedup_key(alert(pod=None)) == "shop|KubePodCrashLooping"


def test_dedup_key_without_namespace_or_alertname():
    bare = Alert.model_validate({"status": "firing", "labels": {}, "startsAt": "2026-12-01T12:00:00Z"})
    assert dedup_key(bare) == "-|-"


def test_dedup_key_label_values_cannot_forge_a_separator():
    # A namespace label is attacker-influenced; a "|" in it must not make two different keys collide.
    forged = alert(namespace="shop|cart", pod=None)
    assert dedup_key(forged) != dedup_key(alert(namespace="shop", pod="cart"))


def test_dedup_key_is_redacted():
    leaky = alert(pod=None).model_copy(
        update={"labels": {"namespace": "shop", "alertname": "DbDown password=hunter2-not-a-token"}}
    )
    assert "hunter2" not in dedup_key(leaky)


def test_dedup_key_hashes_oversized_label_values():
    huge = alert(pod=None).model_copy(update={"labels": {"namespace": "shop", "alertname": "A" * 500}})
    key = dedup_key(huge)
    namespace, _, target = key.partition("|")
    assert namespace == "shop" and target.startswith("sha256:") and len(target) == 71


# --- Postgres ---

pg = pytest.mark.pg


async def rows(pool, sql="SELECT * FROM investigations ORDER BY created_at", params=()):
    async with pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall()


async def execute(pool, sql, params=()):
    async with pool.connection() as conn:
        await conn.execute(sql, params)


def make_queue(pool, **kwargs) -> Queue:
    return Queue(pool, coalesce_window_s=kwargs.pop("coalesce_window_s", 600), **kwargs)


@pg
async def test_enqueue_creates_a_ready_job_with_redacted_alert(pg_pool):
    q = make_queue(pg_pool)
    result = await q.enqueue_or_coalesce(alert(description="db password=hunter2secret failed"))
    assert result.outcome is EnqueueOutcome.NEW
    [row] = await rows(pg_pool)
    assert row["id"] == result.id
    assert row["state"] == "ready" and row["attempts"] == 0 and row["max_attempts"] == 3
    assert row["dedup_key"] == "shop|cart"
    assert "hunter2secret" not in str(row["alerts"])
    assert row["alerts"][0]["labels"]["namespace"] == "shop"


@pg
async def test_same_workload_coalesces_into_the_live_job(pg_pool):
    q = make_queue(pg_pool)
    first = await q.enqueue_or_coalesce(alert())
    second = await q.enqueue_or_coalesce(alert(pod="cart-6f8d9c7b54-zzz22"))
    assert second.id == first.id
    assert second.outcome is EnqueueOutcome.COALESCED
    [row] = await rows(pg_pool)
    assert len(row["alerts"]) == 2


@pg
async def test_running_job_also_absorbs_alerts(pg_pool):
    q = make_queue(pg_pool)
    first = await q.enqueue_or_coalesce(alert())
    await q.claim("w1")
    again = await q.enqueue_or_coalesce(alert())
    assert (again.id, again.outcome) == (first.id, EnqueueOutcome.COALESCED)


@pg
async def test_concurrent_enqueues_for_one_key_yield_one_job(pg_pool):
    q = make_queue(pg_pool)
    results = await asyncio.gather(*(q.enqueue_or_coalesce(alert()) for _ in range(24)))
    assert len({r.id for r in results}) == 1
    assert sum(r.outcome is EnqueueOutcome.NEW for r in results) == 1
    [row] = await rows(pg_pool)
    assert len(row["alerts"]) == 24


@pg
async def test_refire_within_window_attaches_to_the_finished_job(pg_pool):
    q = make_queue(pg_pool)
    first = await q.enqueue_or_coalesce(alert())
    job = await q.claim("w1")
    assert await q.complete(job.id, job.lease_id, COMPLETION)
    await q.record_slack(job.id, ts="1700000000.000100", error=None)
    refire = await q.enqueue_or_coalesce(alert())
    assert (refire.id, refire.outcome) == (first.id, EnqueueOutcome.REFIRE)
    assert refire.refires == 1 and refire.slack_ts == "1700000000.000100"
    [row] = await rows(pg_pool)
    assert row["state"] == "done" and row["refires"] == 1 and len(row["alerts"]) == 2


@pg
async def test_refire_outside_window_starts_a_new_job(pg_pool):
    q = make_queue(pg_pool, coalesce_window_s=60)
    first = await q.enqueue_or_coalesce(alert())
    job = await q.claim("w1")
    await q.complete(job.id, job.lease_id, COMPLETION)
    await execute(pg_pool, "UPDATE investigations SET finished_at = now() - interval '61 seconds'")
    later = await q.enqueue_or_coalesce(alert())
    assert later.outcome is EnqueueOutcome.NEW and later.id != first.id


@pg
async def test_live_job_wins_over_a_recent_done_one(pg_pool):
    q = make_queue(pg_pool)
    await q.enqueue_or_coalesce(alert())
    job = await q.claim("w1")
    await q.complete(job.id, job.lease_id, COMPLETION)
    await execute(pg_pool, "UPDATE investigations SET finished_at = now() - interval '1 hour'")
    live = await q.enqueue_or_coalesce(alert())
    await execute(pg_pool, "UPDATE investigations SET finished_at = now() WHERE state = 'done'")
    again = await q.enqueue_or_coalesce(alert())
    assert (again.id, again.outcome) == (live.id, EnqueueOutcome.COALESCED)


@pg
async def test_claim_leases_the_job_and_counts_the_attempt(pg_pool):
    q = make_queue(pg_pool)
    queued = await q.enqueue_or_coalesce(alert())
    job = await q.claim("w1", lease_s=120)
    assert job.id == queued.id and job.attempts == 1 and job.max_attempts == 3
    assert job.alerts[0]["labels"]["pod"] == "cart-6f8d9c7b54-q7xkz"
    [row] = await rows(pg_pool)
    assert row["state"] == "running" and row["lease_id"] == job.lease_id and row["claimed_by"] == "w1"
    [lease] = await rows(pg_pool, "SELECT lease_expires_at - now() AS left FROM investigations")
    assert 110 < lease["left"].total_seconds() <= 120
    assert await q.claim("w2") is None


@pg
async def test_claim_skips_jobs_not_yet_due(pg_pool):
    q = make_queue(pg_pool)
    await q.enqueue_or_coalesce(alert())
    await execute(pg_pool, "UPDATE investigations SET run_after = now() + interval '1 minute'")
    assert await q.claim("w1") is None


@pg
async def test_concurrent_claimers_never_share_a_job(pg_pool):
    q = make_queue(pg_pool)
    for i in range(12):
        await q.enqueue_or_coalesce(alert(namespace=f"ns{i}"))

    async def drain(worker: str) -> list[uuid.UUID]:
        claimed = []
        while (job := await q.claim(worker)) is not None:
            claimed.append(job.id)
        return claimed

    per_worker = await asyncio.gather(*(drain(f"w{i}") for i in range(6)))
    claimed = [job_id for ids in per_worker for job_id in ids]
    assert len(claimed) == 12
    assert len(set(claimed)) == 12


@pg
async def test_expired_lease_is_reclaimed_with_another_attempt(pg_pool):
    q = make_queue(pg_pool)
    await q.enqueue_or_coalesce(alert())
    first = await q.claim("w1")
    await execute(pg_pool, "UPDATE investigations SET lease_expires_at = now() - interval '1 second'")
    second = await q.claim("w2")
    assert second.id == first.id
    assert second.attempts == 2
    assert second.lease_id != first.lease_id


@pg
async def test_stale_lease_cannot_complete_heartbeat_checkpoint_or_fail(pg_pool):
    q = make_queue(pg_pool)
    await q.enqueue_or_coalesce(alert())
    stale = await q.claim("w1")
    await execute(pg_pool, "UPDATE investigations SET lease_expires_at = now() - interval '1 second'")
    fresh = await q.claim("w2")
    assert not await q.complete(stale.id, stale.lease_id, COMPLETION)
    assert not await q.heartbeat(stale.id, stale.lease_id)
    assert not await q.checkpoint(stale.id, stale.lease_id, {"step": 1})
    assert await q.fail(stale.id, stale.lease_id, "boom") is None
    [row] = await rows(pg_pool)
    assert row["state"] == "running" and row["lease_id"] == fresh.lease_id and row["verdict"] is None
    assert await q.complete(fresh.id, fresh.lease_id, COMPLETION)


@pg
async def test_heartbeat_extends_the_lease(pg_pool):
    q = make_queue(pg_pool)
    await q.enqueue_or_coalesce(alert())
    job = await q.claim("w1", lease_s=5)
    assert await q.heartbeat(job.id, job.lease_id, lease_s=300)
    [lease] = await rows(pg_pool, "SELECT lease_expires_at - now() AS left FROM investigations")
    assert lease["left"].total_seconds() > 290


@pg
async def test_checkpoint_is_stored(pg_pool):
    q = make_queue(pg_pool)
    await q.enqueue_or_coalesce(alert())
    job = await q.claim("w1")
    assert await q.checkpoint(job.id, job.lease_id, {"step": 3})
    [row] = await rows(pg_pool)
    assert row["checkpoint"] == {"step": 3}
    await execute(pg_pool, "UPDATE investigations SET lease_expires_at = now() - interval '1 second'")
    assert (await q.claim("w2")).checkpoint == {"step": 3}


@pg
async def test_complete_stores_the_result_and_releases_the_lease(pg_pool):
    q = make_queue(pg_pool)
    await q.enqueue_or_coalesce(alert())
    job = await q.claim("w1")
    assert await q.complete(job.id, job.lease_id, COMPLETION)
    [row] = await rows(pg_pool)
    assert row["state"] == "done" and row["lease_id"] is None and row["finished_at"] is not None
    assert row["verdict"] == COMPLETION.verdict and row["ledger"] == COMPLETION.ledger
    assert (row["stopped_by"], row["tool_calls"], row["tokens"]) == ("baseline", 1, 0)
    assert not await q.complete(job.id, job.lease_id, COMPLETION)


@pg
async def test_fail_backs_off_exponentially_with_a_redacted_error(pg_pool):
    q = make_queue(pg_pool, base_backoff_s=30)
    await q.enqueue_or_coalesce(alert())
    job = await q.claim("w1")
    assert await q.fail(job.id, job.lease_id, "provider down: api_key=sk-live-abcdef123456") == "ready"
    [row] = await rows(pg_pool, "SELECT *, run_after - now() AS wait FROM investigations")
    assert row["state"] == "ready" and row["lease_id"] is None
    assert "sk-live-abcdef123456" not in row["last_error"] and "provider down" in row["last_error"]
    assert 25 < row["wait"].total_seconds() <= 30

    await execute(pg_pool, "UPDATE investigations SET run_after = now()")
    job = await q.claim("w1")
    await q.fail(job.id, job.lease_id, "again")
    [row] = await rows(pg_pool, "SELECT run_after - now() AS wait FROM investigations")
    assert 55 < row["wait"].total_seconds() <= 60


@pg
async def test_job_is_dead_after_max_attempts(pg_pool):
    q = make_queue(pg_pool)
    await q.enqueue_or_coalesce(alert())
    states = []
    for _ in range(3):
        await execute(pg_pool, "UPDATE investigations SET run_after = now()")
        job = await q.claim("w1")
        states.append(await q.fail(job.id, job.lease_id, f"attempt {job.attempts} failed"))
    assert states == ["ready", "ready", "dead"]
    [row] = await rows(pg_pool)
    assert row["state"] == "dead" and row["attempts"] == 3 and row["last_error"] == "attempt 3 failed"
    assert row["finished_at"] is not None
    await execute(pg_pool, "UPDATE investigations SET run_after = now()")
    assert await q.claim("w1") is None


@pg
async def test_reclaim_after_the_last_attempt_marks_the_job_dead(pg_pool):
    q = make_queue(pg_pool)
    await q.enqueue_or_coalesce(alert(namespace="poison"))
    await q.enqueue_or_coalesce(alert(namespace="healthy"))
    await execute(
        pg_pool,
        "UPDATE investigations SET run_after = now() + interval '1 hour' WHERE dedup_key LIKE 'healthy%%'",
    )
    for attempt in (1, 2, 3):
        job = await q.claim("w1")
        assert job.attempts == attempt
        await execute(pg_pool, "UPDATE investigations SET lease_expires_at = now() - interval '1 second'")
    await execute(pg_pool, "UPDATE investigations SET run_after = now() WHERE dedup_key LIKE 'healthy%%'")
    # The poison job is buried on the way, and the claim still returns the next runnable job.
    nxt = await q.claim("w1")
    assert nxt.alerts[0]["labels"]["namespace"] == "healthy"
    [dead] = await rows(pg_pool, "SELECT * FROM investigations WHERE state = 'dead'")
    assert dead["attempts"] == 3 and "lease expired" in dead["last_error"]


@pg
async def test_concurrent_claims_and_coalescing_do_not_lose_alerts(pg_pool):
    q = make_queue(pg_pool)
    await q.enqueue_or_coalesce(alert())
    await asyncio.gather(q.claim("w1"), *(q.enqueue_or_coalesce(alert()) for _ in range(10)))
    [row] = await rows(pg_pool)
    assert len(row["alerts"]) == 11
