import asyncio
import contextlib
import uuid
from datetime import UTC, datetime, timedelta

import anyio
import pytest

from sherlog.integrations.alertmanager import Alert, dedup_key, stored_alert
from sherlog.store.queue import (
    MAX_ALERTS_PER_JOB,
    MAX_NOTIFY_ATTEMPTS,
    Completion,
    EnqueueOutcome,
    Queue,
)

STARTS = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def alert(
    namespace: str | None = "shop",
    pod: str | None = "cart-6f8d9c7b54-q7xkz",
    *,
    fingerprint: str = "",
    starts_at: datetime = STARTS,
    **annotations,
) -> Alert:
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
            "startsAt": starts_at.isoformat(),
            "fingerprint": fingerprint,
        }
    )


async def enqueue(q: Queue, a: Alert):
    return await q.enqueue_or_coalesce(dedup_key(a), stored_alert(a))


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
    namespace, _, target = dedup_key(huge).partition("|")
    assert namespace == "shop" and target.startswith("sha256:") and len(target) == 71


def test_stored_alert_is_redacted_and_keeps_alertmanager_names():
    stored = stored_alert(alert(description="db password=hunter2secret failed"))
    assert "hunter2secret" not in str(stored)
    assert stored["startsAt"].startswith("2026-12-01T12:00:00") and "fingerprint" in stored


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


async def warm(pool, n: int = 8) -> None:
    """Open `n` connections up front, so the calls under test really run in parallel instead of queueing
    behind connection setup one by one."""
    async with contextlib.AsyncExitStack() as stack:
        for _ in range(n):
            await stack.enter_async_context(pool.connection())


async def finish(q: Queue, slack_ts: str | None = None):
    job = await q.claim("w1")
    assert await q.complete(job.id, job.lease_id, COMPLETION)
    if slack_ts is not None:
        n = await q.claim_notification()
        await q.record_notification(n, ts=slack_ts, error=None)
    return job


@pg
async def test_enqueue_creates_a_ready_job(pg_pool):
    q = make_queue(pg_pool)
    result = await enqueue(q, alert())
    assert result.outcome is EnqueueOutcome.NEW
    [row] = await rows(pg_pool)
    assert row["id"] == result.id
    assert row["state"] == "ready" and row["attempts"] == 0 and row["max_attempts"] == 3
    assert row["dedup_key"] == "shop|cart" and row["alerts"][0]["labels"]["namespace"] == "shop"


@pg
async def test_same_workload_coalesces_into_the_live_job(pg_pool):
    q = make_queue(pg_pool)
    first = await enqueue(q, alert())
    second = await enqueue(q, alert(pod="cart-6f8d9c7b54-zzz22"))
    assert second.id == first.id
    assert second.outcome is EnqueueOutcome.COALESCED
    [row] = await rows(pg_pool)
    assert len(row["alerts"]) == 2


@pg
async def test_running_job_also_absorbs_alerts(pg_pool):
    q = make_queue(pg_pool)
    first = await enqueue(q, alert())
    await q.claim("w1")
    again = await enqueue(q, alert())
    assert (again.id, again.outcome) == (first.id, EnqueueOutcome.COALESCED)


@pg
async def test_the_same_alert_resent_is_not_stored_twice(pg_pool):
    q = make_queue(pg_pool)
    first = await enqueue(q, alert(fingerprint="abc"))
    again = await enqueue(q, alert(fingerprint="abc"))
    later = await enqueue(q, alert(fingerprint="abc", starts_at=STARTS + timedelta(minutes=5)))
    assert (again.id, again.outcome) == (first.id, EnqueueOutcome.DUPLICATE)
    assert later.outcome is EnqueueOutcome.COALESCED
    [row] = await rows(pg_pool)
    assert len(row["alerts"]) == 2


@pg
async def test_alerts_per_job_are_capped_and_overflow_counted(pg_pool):
    q = make_queue(pg_pool)
    for i in range(MAX_ALERTS_PER_JOB + 3):
        await enqueue(q, alert(fingerprint=f"f{i}"))
    [row] = await rows(pg_pool)
    assert len(row["alerts"]) == MAX_ALERTS_PER_JOB and row["alerts_dropped"] == 3


@pg
async def test_concurrent_enqueues_for_one_key_yield_one_job(pg_pool):
    q = make_queue(pg_pool)
    for round_ in range(20):
        await warm(pg_pool)
        results = await asyncio.gather(
            *(enqueue(q, alert(namespace=f"r{round_}")) for _ in range(8)), return_exceptions=True
        )
        assert not [r for r in results if isinstance(r, BaseException)], results
        assert sum(r.outcome is EnqueueOutcome.NEW for r in results) == 1
        assert len({r.id for r in results}) == 1
    counts = await rows(pg_pool, "SELECT jsonb_array_length(alerts) AS n FROM investigations")
    assert [c["n"] for c in counts] == [8] * 20


@pg
async def test_refire_within_window_attaches_to_the_finished_job(pg_pool):
    q = make_queue(pg_pool)
    first = await enqueue(q, alert())
    await finish(q, slack_ts="1700000000.000100")
    refire = await enqueue(q, alert(starts_at=datetime.now(UTC) + timedelta(seconds=5)))
    assert (refire.id, refire.outcome, refire.refires) == (first.id, EnqueueOutcome.REFIRE, 1)
    [row] = await rows(pg_pool)
    assert row["state"] == "done" and row["refires"] == 1 and len(row["alerts"]) == 2
    assert row["refire_pending"] is True


@pg
async def test_alertmanager_resending_the_old_alert_is_not_a_refire(pg_pool):
    q = make_queue(pg_pool)
    first = await enqueue(q, alert())
    await finish(q)
    # Same startsAt (before the job finished): Alertmanager's repeat_interval, not a new firing.
    again = await enqueue(q, alert())
    assert (again.id, again.outcome) == (first.id, EnqueueOutcome.DUPLICATE)
    [row] = await rows(pg_pool)
    assert row["refires"] == 0 and len(row["alerts"]) == 1 and row["refire_pending"] is False


@pg
async def test_refire_outside_window_starts_a_new_job(pg_pool):
    q = make_queue(pg_pool, coalesce_window_s=60)
    first = await enqueue(q, alert())
    await finish(q)
    await execute(pg_pool, "UPDATE investigations SET finished_at = now() - interval '61 seconds'")
    later = await enqueue(q, alert())
    assert later.outcome is EnqueueOutcome.NEW and later.id != first.id


@pg
async def test_live_job_wins_over_a_recent_done_one(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert())
    await finish(q)
    await execute(pg_pool, "UPDATE investigations SET finished_at = now() - interval '1 hour'")
    live = await enqueue(q, alert())
    await execute(pg_pool, "UPDATE investigations SET finished_at = now() WHERE state = 'done'")
    again = await enqueue(q, alert(starts_at=datetime.now(UTC) + timedelta(seconds=5)))
    assert (again.id, again.outcome) == (live.id, EnqueueOutcome.COALESCED)


@pg
async def test_claim_leases_the_job_and_counts_the_attempt(pg_pool):
    q = make_queue(pg_pool)
    queued = await enqueue(q, alert())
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
    await enqueue(q, alert())
    await execute(pg_pool, "UPDATE investigations SET run_after = now() + interval '1 minute'")
    assert await q.claim("w1") is None


@pg
async def test_claim_closes_stale_ready_jobs_instead_of_running_them(pg_pool):
    q = make_queue(pg_pool, stale_after_s=3600)
    old = await enqueue(q, alert(namespace="old"))
    fresh = await enqueue(q, alert(namespace="fresh"))
    await execute(
        pg_pool, "UPDATE investigations SET created_at = now() - interval '2 hours' WHERE id = %s", (old.id,)
    )
    job = await q.claim("w1")
    assert job.id == fresh.id
    [stale] = await rows(pg_pool, "SELECT * FROM investigations WHERE id = %s", (old.id,))
    assert stale["state"] == "done" and stale["stopped_by"] == "stale" and stale["finished_at"] is not None


@pg
async def test_concurrent_claimers_never_share_a_job(pg_pool):
    q = make_queue(pg_pool)
    for i in range(12):
        await enqueue(q, alert(namespace=f"ns{i}"))
    await warm(pg_pool)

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
async def test_claim_skips_a_row_another_transaction_has_locked(pg_pool):
    q = make_queue(pg_pool)
    a = await enqueue(q, alert(namespace="a"))
    b = await enqueue(q, alert(namespace="b"))
    async with pg_pool.connection() as holder, holder.transaction():
        await holder.execute("SELECT id FROM investigations WHERE id = %s FOR UPDATE", (a.id,))
        with anyio.fail_after(2):
            job = await q.claim("w1")
    assert job.id == b.id


@pg
async def test_expired_lease_is_reclaimed_with_another_attempt(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert())
    first = await q.claim("w1")
    await execute(pg_pool, "UPDATE investigations SET lease_expires_at = now() - interval '1 second'")
    second = await q.claim("w2")
    assert second.id == first.id
    assert second.attempts == 2
    assert second.lease_id != first.lease_id


@pg
async def test_stale_lease_cannot_complete_heartbeat_checkpoint_fail_or_release(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert())
    stale = await q.claim("w1")
    await execute(pg_pool, "UPDATE investigations SET lease_expires_at = now() - interval '1 second'")
    fresh = await q.claim("w2")
    assert not await q.complete(stale.id, stale.lease_id, COMPLETION)
    assert not await q.heartbeat(stale.id, stale.lease_id)
    assert not await q.checkpoint(stale.id, stale.lease_id, {"step": 1})
    assert await q.fail(stale.id, stale.lease_id, "boom") is None
    assert not await q.release(stale.id, stale.lease_id)
    [row] = await rows(pg_pool)
    assert row["state"] == "running" and row["lease_id"] == fresh.lease_id and row["verdict"] is None
    assert await q.complete(fresh.id, fresh.lease_id, COMPLETION)


@pg
async def test_release_hands_the_job_back_without_counting_the_attempt(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert())
    job = await q.claim("w1")
    assert await q.release(job.id, job.lease_id)
    [row] = await rows(pg_pool)
    assert row["state"] == "ready" and row["attempts"] == 0 and row["lease_id"] is None
    again = await q.claim("w2")
    assert again.id == job.id and again.attempts == 1


@pg
async def test_heartbeat_extends_the_lease(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert())
    job = await q.claim("w1", lease_s=5)
    assert await q.heartbeat(job.id, job.lease_id, lease_s=300)
    [lease] = await rows(pg_pool, "SELECT lease_expires_at - now() AS left FROM investigations")
    assert lease["left"].total_seconds() > 290


@pg
async def test_checkpoint_is_stored(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert())
    job = await q.claim("w1")
    assert await q.checkpoint(job.id, job.lease_id, {"step": 3})
    [row] = await rows(pg_pool)
    assert row["checkpoint"] == {"step": 3}
    await execute(pg_pool, "UPDATE investigations SET lease_expires_at = now() - interval '1 second'")
    assert (await q.claim("w2")).checkpoint == {"step": 3}


@pg
async def test_complete_stores_the_result_and_releases_the_lease(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert())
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
    await enqueue(q, alert())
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
    await enqueue(q, alert())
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
    await enqueue(q, alert(namespace="poison"))
    await enqueue(q, alert(namespace="healthy"))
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
    await enqueue(q, alert())
    await warm(pg_pool)
    results = await asyncio.gather(
        q.claim("w1"), *(enqueue(q, alert()) for _ in range(10)), return_exceptions=True
    )
    assert not [r for r in results if isinstance(r, BaseException)], results
    [row] = await rows(pg_pool)
    assert len(row["alerts"]) == 11


# --- the Slack outbox ---


@pg
async def test_finished_and_dead_jobs_owe_one_message_each(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert(namespace="a"))
    await enqueue(q, alert(namespace="b"))
    done = await finish(q)
    dead = await q.claim("w1")
    await execute(pg_pool, "UPDATE investigations SET attempts = max_attempts WHERE id = %s", (dead.id,))
    await q.fail(dead.id, dead.lease_id, "boom token=abcdef0123456789secret")

    first = await q.claim_notification()
    second = await q.claim_notification()
    assert {first.id, second.id} == {done.id, dead.id}
    assert {first.kind, second.kind} == {"message"}
    dead_note = first if first.id == dead.id else second
    assert dead_note.state == "dead" and "abcdef0123456789secret" not in dead_note.last_error
    # Both are leased for a minute: nothing else is owed meanwhile.
    assert await q.claim_notification() is None
    await q.record_notification(first, ts="1.1", error=None)
    await execute(pg_pool, "UPDATE investigations SET notify_after = now() - interval '1 second'")
    [remaining] = [await q.claim_notification()]
    assert remaining.id == second.id


@pg
async def test_failed_post_backs_off_records_a_redacted_error_and_gives_up(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert())
    await finish(q)
    for attempt in range(MAX_NOTIFY_ATTEMPTS):
        n = await q.claim_notification()
        assert n is not None, attempt
        await q.record_notification(n, ts=None, error="channel_not_found token=xoxb-123456789012-abc")
        [row] = await rows(pg_pool, "SELECT *, notify_after - now() AS wait FROM investigations")
        assert "xoxb-123456789012" not in row["slack_error"]
        assert row["wait"].total_seconds() > 50
        await execute(pg_pool, "UPDATE investigations SET notify_after = now() - interval '1 second'")
    assert await q.claim_notification() is None


@pg
async def test_refire_note_is_owed_once_per_new_refire(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert())
    await finish(q, slack_ts="1700000000.000100")
    assert await q.claim_notification() is None
    await enqueue(q, alert(starts_at=datetime.now(UTC) + timedelta(seconds=5)))
    note = await q.claim_notification()
    assert (note.kind, note.refires, note.slack_ts) == ("refire", 1, "1700000000.000100")
    # Another re-fire lands while the note is being posted: it stays owed.
    await enqueue(q, alert(starts_at=datetime.now(UTC) + timedelta(seconds=10)))
    await q.record_notification(note, ts="1700000000.000200", error=None)
    [row] = await rows(pg_pool)
    assert row["slack_ts"] == "1700000000.000100" and row["refire_pending"] is True
    await execute(pg_pool, "UPDATE investigations SET notify_after = NULL")
    again = await q.claim_notification()
    await q.record_notification(again, ts="1700000000.000300", error=None)
    assert (await rows(pg_pool))[0]["refire_pending"] is False


@pg
async def test_old_finished_jobs_are_never_announced(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert())
    await finish(q)
    await execute(pg_pool, "UPDATE investigations SET finished_at = now() - interval '2 days'")
    assert await q.claim_notification() is None


@pg
async def test_stats_count_live_and_dead_jobs_and_the_oldest_wait(pg_pool):
    q = make_queue(pg_pool)
    empty = await q.stats()
    assert empty.depth == {"ready": 0, "running": 0, "dead": 0} and empty.oldest_ready_age_s == 0
    await enqueue(q, alert(namespace="a"))
    await enqueue(q, alert(namespace="b"))
    await q.claim("w1")
    await execute(
        pg_pool, "UPDATE investigations SET created_at = now() - interval '90 seconds' WHERE state = 'ready'"
    )
    stats = await q.stats()
    assert stats.depth == {"ready": 1, "running": 1, "dead": 0}
    assert 89 < stats.oldest_ready_age_s < 120


@pg
async def test_a_genuine_refire_resent_is_not_counted_twice(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert(fingerprint="fp"))
    await finish(q, slack_ts="1.1")
    refire = alert(fingerprint="fp", starts_at=datetime.now(UTC) + timedelta(seconds=5))
    first = await enqueue(q, refire)
    note = await q.claim_notification()
    await q.record_notification(note, ts="1.2", error=None)
    again = await enqueue(q, refire)
    assert (first.outcome, again.outcome) == (EnqueueOutcome.REFIRE, EnqueueOutcome.DUPLICATE)
    [row] = await rows(pg_pool)
    assert row["refires"] == 1 and len(row["alerts"]) == 2 and row["refire_pending"] is False


@pg
@pytest.mark.parametrize("existing", [False, True], ids=["no-job-yet", "live-job"])
async def test_concurrent_identical_alerts_are_stored_once(pg_pool, existing):
    # Alertmanager in HA sends the same alert from every replica at once.
    q = make_queue(pg_pool)
    if existing:
        await enqueue(q, alert(fingerprint="other"))
    for round_ in range(10):
        await warm(pg_pool)
        same = alert(fingerprint=f"fp{round_}")
        results = await asyncio.gather(*(enqueue(q, same) for _ in range(8)), return_exceptions=True)
        assert not [r for r in results if isinstance(r, BaseException)], results
    [row] = await rows(pg_pool)
    fingerprints = [a["fingerprint"] for a in row["alerts"]]
    assert len(fingerprints) == len(set(fingerprints)) == 10 + existing
    assert row["alerts_dropped"] == 0


@pg
async def test_claim_notification_skips_a_row_another_transaction_has_locked(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert(namespace="a"))
    first = await finish(q)
    await enqueue(q, alert(namespace="b"))
    second = await finish(q)
    async with pg_pool.connection() as holder, holder.transaction():
        await holder.execute("SELECT id FROM investigations WHERE id = %s FOR UPDATE", (first.id,))
        with anyio.fail_after(2):
            owed = await q.claim_notification()
    assert owed.id == second.id


@pg
async def test_a_successful_post_resets_the_retry_budget_for_the_next_message(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert())
    await finish(q)
    for _ in range(MAX_NOTIFY_ATTEMPTS - 1):
        n = await q.claim_notification()
        await q.record_notification(n, ts=None, error="timeout")
        await execute(pg_pool, "UPDATE investigations SET notify_after = NULL")
    n = await q.claim_notification()
    await q.record_notification(n, ts="1.1", error=None)
    # The verdict needed every retry but one; its re-fire note still gets a full budget.
    await enqueue(q, alert(starts_at=datetime.now(UTC) + timedelta(seconds=5)))
    for _ in range(2):
        note = await q.claim_notification()
        assert note is not None and note.kind == "refire"
        await q.record_notification(note, ts=None, error="timeout")
        await execute(pg_pool, "UPDATE investigations SET notify_after = NULL")


# --- text Postgres cannot store (F1) ---


def test_pg_safe_strips_what_postgres_cannot_store_from_every_string():
    from sherlog.store.db import pg_safe

    value = {"a\x00": ["x\x01y", ("\ud800ok", 3)], "keep": "tab\tnl\ncr\r", "n": None, "f": 1.5}
    assert pg_safe(value) == {"a": ["xy", ("ok", 3)], "keep": "tab\tnl\ncr\r", "n": None, "f": 1.5}
    assert pg_safe("del\x7f") == "del"


def test_pg_safe_redacts_a_secret_a_control_char_had_split():
    from sherlog.store.db import pg_safe

    github = "ghp_" + "A" * 18 + "\x00" + "B" * 18
    aws = "AKIA\x00IOSFODNN7EXAMPLE"
    stored = pg_safe({"summary": f"token {github}", "note": [f"key {aws}"]})
    assert "ghp_" + "A" * 18 + "B" * 18 not in str(stored)
    assert "AKIAIOSFODNN7EXAMPLE" not in str(stored)


@pg
async def test_an_alert_with_a_nul_and_control_chars_is_queued_without_them(pg_pool):
    q = make_queue(pg_pool)
    result = await enqueue(q, alert(description="disk\u0000 full\x07\tsoon\ud800", **{"k\u0000ey": "v"}))
    assert result.outcome is EnqueueOutcome.NEW
    [row] = await rows(pg_pool)
    assert row["alerts"][0]["annotations"] == {"description": "disk full\tsoon", "key": "v"}


@pg
async def test_checkpoint_complete_and_fail_store_text_with_a_nul(pg_pool):
    q = make_queue(pg_pool)
    await enqueue(q, alert())
    job = await q.claim("w1")
    finding = {"id": "F1", "claim": "pod\u0000 OOMKilled", "evidence_ref": "tool_call://kube_events/1"}
    action = {"name": "kube_events", "arguments": '{"namespace": "shop\u0000"}'}
    assert await q.checkpoint(job.id, job.lease_id, {"queue": [action], "ledger": {"findings": [finding]}})
    [row] = await rows(pg_pool)
    assert row["checkpoint"]["ledger"]["findings"][0]["claim"] == "pod OOMKilled"
    assert row["checkpoint"]["queue"][0]["arguments"] == '{"namespace":"shop"}'  # redacted as JSON once valid
    assert await q.fail(job.id, job.lease_id, "ValueError: bad\u0000 reply") == "ready"
    [row] = await rows(pg_pool)
    assert row["last_error"] == "ValueError: bad reply"
    await execute(pg_pool, "UPDATE investigations SET run_after = now()")
    job = await q.claim("w1")
    verdict = Completion(
        verdict={"primary_category": "memory-limit", "summary": "OOM\u0000 killed"},
        ledger={"next_id": 2, "findings": [finding]},
        stopped_by="concluded",
        provider="groq",
        tokens=10,
        tool_calls=1,
    )
    assert await q.complete(job.id, job.lease_id, verdict)
    [row] = await rows(pg_pool)
    assert row["verdict"]["summary"] == "OOM killed"
    assert row["ledger"]["findings"][0]["claim"] == "pod OOMKilled"
