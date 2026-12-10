"""The investigation queue: Postgres rows claimed with `FOR UPDATE SKIP LOCKED` and held by renewable leases,
plus the Slack outbox drained from the same table.

Every claim, heartbeat and completion is its own short transaction (autocommit or one `conn.transaction()`),
because a transaction held across an investigation would pin the vacuum horizon for minutes (§23). Every write
after the claim is guarded by `lease_id`, so a worker whose lease was reclaimed can no longer touch the job.

Callers pass alerts already redacted (`integrations.alertmanager.stored_alert`); the other free text this
module persists (errors, checkpoints, results) is redacted here, at the write. Everything written is passed
through `pg_safe` here too, so a NUL in an alert or a model's reply cannot make a write fail.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from psycopg.types.json import Jsonb

from sherlog.context.redact import redact
from sherlog.store.db import Pool, connection, pg_safe

DEFAULT_LEASE_S = 120
# Coalesced alerts beyond this are counted (alerts_dropped), not stored: a storm must not grow one row without
# bound.
MAX_ALERTS_PER_JOB = 50
NOTIFY_LEASE_S = 60
MAX_NOTIFY_ATTEMPTS = 5
# Messages older than this are not sent at all: turning Slack on must not flood the channel with history.
NOTIFY_MAX_AGE_S = 86400


class EnqueueOutcome(StrEnum):
    NEW = "new"
    COALESCED = "coalesced"
    # Nothing new to investigate, so nothing stored: the same alert (fingerprint and startsAt) already on the
    # live or recently finished job, or any alert for a finished job's key that started before the job
    # finished (Alertmanager re-sends firing alerts every repeat_interval; that verdict covers such an alert).
    DUPLICATE = "duplicate"
    REFIRE = "refire"


@dataclass(frozen=True)
class Enqueued:
    id: uuid.UUID
    outcome: EnqueueOutcome
    refires: int = 0


@dataclass(frozen=True)
class Job:
    """A claimed job. `lease_id` is the proof of ownership every later write must present."""

    id: uuid.UUID
    lease_id: uuid.UUID
    attempts: int
    max_attempts: int
    alerts: list[dict[str, Any]]
    checkpoint: dict[str, Any] | None


@dataclass(frozen=True)
class Completion:
    verdict: dict[str, Any] | None
    ledger: dict[str, Any]
    stopped_by: str
    provider: str | None
    tokens: int
    tool_calls: int


@dataclass(frozen=True)
class Notification:
    """A Slack message owed: the verdict (or failure) message, or a re-fire note in its thread."""

    id: uuid.UUID
    kind: Literal["message", "refire"]
    state: str
    alerts: list[dict[str, Any]]
    verdict: dict[str, Any] | None
    stopped_by: str | None
    last_error: str | None
    refires: int
    slack_ts: str | None


@dataclass(frozen=True)
class QueueStats:
    depth: dict[str, int]
    oldest_ready_age_s: float


def _probe(alert: dict[str, Any]) -> Jsonb | None:
    # Without a fingerprint two alerts cannot be told apart, so none counts as a duplicate.
    fingerprint = alert.get("fingerprint")
    if not fingerprint:
        return None
    return Jsonb([{"fingerprint": fingerprint, "startsAt": alert.get("startsAt")}])


class Queue:
    def __init__(
        self,
        pool: Pool,
        *,
        coalesce_window_s: int,
        stale_after_s: int = 3600,
        base_backoff_s: int = 30,
        max_backoff_s: int = 900,
    ) -> None:
        self.pool = pool
        self.coalesce_window_s = coalesce_window_s
        self.stale_after_s = stale_after_s
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s

    async def enqueue_or_coalesce(self, key: str, alert: dict[str, Any]) -> Enqueued:
        """Attach a (redacted) alert to the live job for `key`, else to a job with that key finished within
        the coalesce window (a re-fire, if the alert started after that job finished), else start a new
        job."""
        alert = pg_safe(alert)
        params = {
            "key": key,
            "alerts": Jsonb([alert]),
            "probe": _probe(alert),
            "starts_at": alert.get("startsAt"),
            "window": self.coalesce_window_s,
            "cap": MAX_ALERTS_PER_JOB,
        }
        async with connection(self.pool) as conn, conn.transaction():
            cur = await conn.execute(
                """
                SELECT id FROM investigations
                 WHERE dedup_key = %(key)s AND state IN ('ready', 'running')
                   AND %(probe)s::jsonb IS NOT NULL AND alerts @> %(probe)s::jsonb
                """,
                params,
            )
            live_duplicate = await cur.fetchone()
            if live_duplicate is not None:
                return Enqueued(live_duplicate["id"], EnqueueOutcome.DUPLICATE)
            # A live job takes precedence: re-fires only attach to a finished job when nothing is in flight.
            cur = await conn.execute(
                """
                SELECT id, finished_at, %(starts_at)s::timestamptz > finished_at AS newer,
                       (%(probe)s::jsonb IS NOT NULL AND alerts @> %(probe)s::jsonb) AS stored
                  FROM investigations
                 WHERE dedup_key = %(key)s AND state = 'done'
                   AND finished_at > now() - make_interval(secs => %(window)s)
                   AND NOT EXISTS (SELECT 1 FROM investigations
                                    WHERE dedup_key = %(key)s AND state IN ('ready', 'running'))
                 ORDER BY finished_at DESC
                 LIMIT 1
                   FOR UPDATE
                """,
                params,
            )
            recent = await cur.fetchone()
            if recent is not None:
                if recent["stored"] or not recent["newer"]:
                    return Enqueued(recent["id"], EnqueueOutcome.DUPLICATE)
                cur = await conn.execute(
                    """
                    UPDATE investigations
                       SET refires = refires + 1, refire_pending = true,
                           alerts = CASE WHEN jsonb_array_length(alerts) >= %(cap)s THEN alerts
                                         ELSE alerts || %(alerts)s END,
                           alerts_dropped = alerts_dropped
                               + CASE WHEN jsonb_array_length(alerts) >= %(cap)s THEN 1 ELSE 0 END,
                           updated_at = now()
                     WHERE id = %(id)s
                    RETURNING id, refires
                    """,
                    {**params, "id": recent["id"]},
                )
                refired = await cur.fetchone()
                assert refired is not None  # noqa: S101  # the row is locked by this transaction
                return Enqueued(refired["id"], EnqueueOutcome.REFIRE, refired["refires"])
            # One statement, so two webhooks racing on the same key still end up with one job: the loser's
            # insert turns into the append. The containment test is repeated here because the SELECT above can
            # race (Alertmanager in HA posts the same alert from every replica at once); ON CONFLICT re-reads
            # the locked row, so of two identical concurrent alerts only one is appended.
            cur = await conn.execute(
                """
                INSERT INTO investigations (dedup_key, alerts) VALUES (%(key)s, %(alerts)s)
                ON CONFLICT (dedup_key) WHERE state IN ('ready', 'running')
                DO UPDATE SET
                    alerts = CASE WHEN %(probe)s::jsonb IS NOT NULL
                                       AND investigations.alerts @> %(probe)s::jsonb
                                  THEN investigations.alerts
                                  WHEN jsonb_array_length(investigations.alerts) >= %(cap)s
                                  THEN investigations.alerts
                                  ELSE investigations.alerts || EXCLUDED.alerts END,
                    alerts_dropped = investigations.alerts_dropped
                        + CASE WHEN %(probe)s::jsonb IS NOT NULL AND investigations.alerts @> %(probe)s::jsonb
                               THEN 0
                               WHEN jsonb_array_length(investigations.alerts) >= %(cap)s THEN 1
                               ELSE 0 END,
                    updated_at = now()
                RETURNING id, (xmax = 0) AS inserted
                """,
                params,
            )
            row = await cur.fetchone()
        assert row is not None  # noqa: S101  # INSERT ... RETURNING always returns the row
        outcome = EnqueueOutcome.NEW if row["inserted"] else EnqueueOutcome.COALESCED
        return Enqueued(row["id"], outcome)

    async def claim(self, worker_id: str, lease_s: int = DEFAULT_LEASE_S) -> Job | None:
        """Lease the next due job: a ready one whose `run_after` has passed, or a running one whose lease
        expired (its worker died). Ready jobs older than `stale_after_s` are closed as stale first (their
        alerts are hours old; the outbox still reports them), and a reclaimed job that has used all its
        attempts is marked dead, with the claim moving on."""
        async with connection(self.pool) as conn:
            await conn.execute(
                """
                UPDATE investigations
                   SET state = 'done', stopped_by = 'stale', finished_at = now(), updated_at = now()
                 WHERE state = 'ready' AND created_at < now() - make_interval(secs => %s)
                """,
                (self.stale_after_s,),
            )
        while True:
            async with connection(self.pool) as conn:
                cur = await conn.execute(
                    """
                    WITH next AS (
                        SELECT id FROM investigations
                         WHERE (state = 'ready' AND run_after <= now())
                            OR (state = 'running' AND lease_expires_at < now())
                         ORDER BY run_after, created_at
                         LIMIT 1
                           FOR UPDATE SKIP LOCKED)
                    UPDATE investigations AS i
                       SET state = CASE WHEN i.attempts >= i.max_attempts THEN 'dead' ELSE 'running' END,
                           attempts = CASE WHEN i.attempts >= i.max_attempts THEN i.attempts
                                           ELSE i.attempts + 1 END,
                           lease_id = CASE WHEN i.attempts >= i.max_attempts THEN NULL
                                           ELSE gen_random_uuid() END,
                           lease_expires_at = CASE WHEN i.attempts >= i.max_attempts THEN NULL
                                                   ELSE now() + make_interval(secs => %(lease)s) END,
                           last_error = CASE WHEN i.attempts >= i.max_attempts
                                             THEN 'lease expired on the last attempt' ELSE i.last_error END,
                           finished_at = CASE WHEN i.attempts >= i.max_attempts THEN now() END,
                           claimed_by = %(worker)s,
                           updated_at = now()
                      FROM next
                     WHERE i.id = next.id
                    RETURNING i.id, i.state, i.lease_id, i.attempts, i.max_attempts, i.alerts, i.checkpoint
                    """,
                    {"lease": lease_s, "worker": worker_id},
                )
                row = await cur.fetchone()
            if row is None:
                return None
            if row["state"] == "running":
                return Job(
                    id=row["id"],
                    lease_id=row["lease_id"],
                    attempts=row["attempts"],
                    max_attempts=row["max_attempts"],
                    alerts=row["alerts"],
                    checkpoint=row["checkpoint"],
                )

    async def claim_overdue(self, worker_id: str, lease_s: int = DEFAULT_LEASE_S) -> Job | None:
        """Lease the oldest ready job past `stale_after_s` instead of closing it as stale. Only for a worker
        the daily breaker keeps from starting investigations: it gives such a job the rules baseline, so a
        tripped day ends in verdicts rather than a burst of "no verdict (stale)" messages."""
        async with connection(self.pool) as conn:
            cur = await conn.execute(
                """
                WITH next AS (
                    SELECT id FROM investigations
                     WHERE state = 'ready' AND created_at < now() - make_interval(secs => %(stale)s)
                     ORDER BY created_at
                     LIMIT 1
                       FOR UPDATE SKIP LOCKED)
                UPDATE investigations AS i
                   SET state = 'running', attempts = i.attempts + 1, lease_id = gen_random_uuid(),
                       lease_expires_at = now() + make_interval(secs => %(lease)s), claimed_by = %(worker)s,
                       updated_at = now()
                  FROM next
                 WHERE i.id = next.id
                RETURNING i.id, i.lease_id, i.attempts, i.max_attempts, i.alerts, i.checkpoint
                """,
                {"stale": self.stale_after_s, "lease": lease_s, "worker": worker_id},
            )
            row = await cur.fetchone()
        return None if row is None else Job(**row)

    async def _guarded(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        async with connection(self.pool) as conn:
            cur = await conn.execute(sql, params)  # type: ignore[arg-type]  # fixed SQL from this module
            return await cur.fetchone()

    async def heartbeat(self, job_id: uuid.UUID, lease_id: uuid.UUID, lease_s: int = DEFAULT_LEASE_S) -> bool:
        """Extend the lease; False means it was lost and the run must stop."""
        row = await self._guarded(
            """
            UPDATE investigations
               SET lease_expires_at = now() + make_interval(secs => %(lease)s), updated_at = now()
             WHERE id = %(id)s AND lease_id = %(lease_id)s AND state = 'running'
            RETURNING id
            """,
            {"id": job_id, "lease_id": lease_id, "lease": lease_s},
        )
        return row is not None

    async def checkpoint(self, job_id: uuid.UUID, lease_id: uuid.UUID, data: dict[str, Any]) -> bool:
        """Save resumable state (redacted) for the next attempt."""
        row = await self._guarded(
            """
            UPDATE investigations SET checkpoint = %(data)s, updated_at = now()
             WHERE id = %(id)s AND lease_id = %(lease_id)s AND state = 'running'
            RETURNING id
            """,
            {"id": job_id, "lease_id": lease_id, "data": Jsonb(pg_safe(redact(data)))},
        )
        return row is not None

    async def complete(self, job_id: uuid.UUID, lease_id: uuid.UUID, result: Completion) -> bool:
        """Store the outcome and finish the job (its Slack message is then owed through the outbox)."""
        row = await self._guarded(
            """
            UPDATE investigations
               SET state = 'done', verdict = %(verdict)s, ledger = %(ledger)s, stopped_by = %(stopped_by)s,
                   provider = %(provider)s, tokens = %(tokens)s, tool_calls = %(tool_calls)s,
                   lease_id = NULL, lease_expires_at = NULL, finished_at = now(), updated_at = now()
             WHERE id = %(id)s AND lease_id = %(lease_id)s AND state = 'running'
            RETURNING id
            """,
            {
                "id": job_id,
                "lease_id": lease_id,
                "verdict": None if result.verdict is None else Jsonb(pg_safe(redact(result.verdict))),
                "ledger": Jsonb(pg_safe(redact(result.ledger))),
                "stopped_by": pg_safe(result.stopped_by),
                "provider": pg_safe(result.provider),
                "tokens": result.tokens,
                "tool_calls": result.tool_calls,
            },
        )
        return row is not None

    async def fail(
        self, job_id: uuid.UUID, lease_id: uuid.UUID, error: str
    ) -> Literal["ready", "dead"] | None:
        """Record a failed attempt: back to `ready` after an exponential backoff, or `dead` once every attempt
        is used. None means the lease was lost (nothing was written)."""
        row = await self._guarded(
            """
            UPDATE investigations
               SET state = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'ready' END,
                   run_after = now() + make_interval(
                       secs => least(%(base)s * power(2, greatest(attempts - 1, 0)), %(cap)s)),
                   finished_at = CASE WHEN attempts >= max_attempts THEN now() END,
                   last_error = %(error)s, lease_id = NULL, lease_expires_at = NULL, updated_at = now()
             WHERE id = %(id)s AND lease_id = %(lease_id)s AND state = 'running'
            RETURNING state
            """,
            {
                "id": job_id,
                "lease_id": lease_id,
                "error": pg_safe(redact(error)),
                "base": self.base_backoff_s,
                "cap": self.max_backoff_s,
            },
        )
        return None if row is None else row["state"]

    async def release(self, job_id: uuid.UUID, lease_id: uuid.UUID) -> bool:
        """Hand a job back unfinished (worker shutting down): ready at once, and the attempt not counted."""
        row = await self._guarded(
            """
            UPDATE investigations
               SET state = 'ready', attempts = greatest(attempts - 1, 0), run_after = now(),
                   lease_id = NULL, lease_expires_at = NULL, updated_at = now()
             WHERE id = %(id)s AND lease_id = %(lease_id)s AND state = 'running'
            RETURNING id
            """,
            {"id": job_id, "lease_id": lease_id},
        )
        return row is not None

    async def claim_notification(self) -> Notification | None:
        """Lease the oldest owed Slack message for NOTIFY_LEASE_S. Delivery is at least once: a worker that
        dies between posting and `record_notification` leaves it to be posted again."""
        async with connection(self.pool) as conn:
            cur = await conn.execute(
                """
                WITH next AS (
                    SELECT id FROM investigations
                     WHERE ((state IN ('done', 'dead') AND slack_ts IS NULL) OR refire_pending)
                       AND finished_at > now() - make_interval(secs => %(max_age)s)
                       AND notify_attempts < %(max_attempts)s
                       AND (notify_after IS NULL OR notify_after <= now())
                     ORDER BY finished_at
                     LIMIT 1
                       FOR UPDATE SKIP LOCKED)
                UPDATE investigations AS i
                   SET notify_after = now() + make_interval(secs => %(lease)s)
                  FROM next
                 WHERE i.id = next.id
                RETURNING i.id, i.state, i.alerts, i.verdict, i.stopped_by, i.last_error, i.refires,
                          i.slack_ts
                """,
                {"max_age": NOTIFY_MAX_AGE_S, "max_attempts": MAX_NOTIFY_ATTEMPTS, "lease": NOTIFY_LEASE_S},
            )
            row = await cur.fetchone()
        if row is None:
            return None
        return Notification(kind="message" if row["slack_ts"] is None else "refire", **row)

    async def record_notification(self, n: Notification, *, ts: str | None, error: str | None) -> None:
        """After a post: remember the message ts (a refire note keeps the original), or the redacted error and
        a backoff before the next try. A re-fire that arrived meanwhile stays pending."""
        if error is not None:
            sql = """
                UPDATE investigations
                   SET slack_error = %(error)s, notify_attempts = notify_attempts + 1,
                       notify_after = now()
                           + make_interval(secs => least(60 * power(2, notify_attempts), 3600)),
                       updated_at = now()
                 WHERE id = %(id)s
            """
        else:
            sql = """
                UPDATE investigations
                   SET slack_ts = coalesce(slack_ts, %(ts)s), slack_error = NULL, notify_after = NULL,
                       -- Each message gets its own retry budget: a verdict that needed retries must not
                       -- starve the re-fire notes that follow it.
                       notify_attempts = 0, refire_pending = refires <> %(seen)s, updated_at = now()
                 WHERE id = %(id)s
            """
        async with connection(self.pool) as conn:
            await conn.execute(
                sql,  # type: ignore[arg-type]  # fixed SQL from this module
                {
                    "id": n.id,
                    "ts": ts,
                    "seen": n.refires,
                    "error": None if error is None else pg_safe(redact(error)),
                },
            )

    async def stats(self) -> QueueStats:
        """Live jobs by state and how long the oldest ready one has waited (0 when none)."""
        async with connection(self.pool) as conn:
            cur = await conn.execute(
                """
                SELECT state, count(*) AS n, min(created_at) FILTER (WHERE state = 'ready') AS oldest
                  FROM investigations WHERE state IN ('ready', 'running', 'dead') GROUP BY state
                """
            )
            rows = await cur.fetchall()
            now_row = await (await conn.execute("SELECT now() AS now")).fetchone()
        assert now_row is not None  # noqa: S101  # SELECT now() always returns a row
        depth = {state: 0 for state in ("ready", "running", "dead")} | {r["state"]: r["n"] for r in rows}
        oldest: datetime | None = next((r["oldest"] for r in rows if r["oldest"] is not None), None)
        age = 0.0 if oldest is None else (now_row["now"] - oldest).total_seconds()
        return QueueStats(depth=depth, oldest_ready_age_s=age)
