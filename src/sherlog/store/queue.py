"""The investigation queue: Postgres rows claimed with `FOR UPDATE SKIP LOCKED` and held by renewable leases.

Every claim, heartbeat and completion is its own short transaction (autocommit or one `conn.transaction()`),
because a transaction held across an investigation would pin the vacuum horizon for minutes (§23). Every write
after the claim is guarded by `lease_id`, so a worker whose lease was reclaimed can no longer touch the job.
"""

import hashlib
import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import quote

from psycopg.types.json import Jsonb

from sherlog.context.redact import redact
from sherlog.integrations.alertmanager import Alert, workload_of
from sherlog.store.db import Pool

DEFAULT_LEASE_S = 120
_KEY_PART_MAX = 200


class EnqueueOutcome(StrEnum):
    NEW = "new"
    COALESCED = "coalesced"
    REFIRE = "refire"


@dataclass(frozen=True)
class Enqueued:
    id: uuid.UUID
    outcome: EnqueueOutcome
    refires: int = 0
    # The finished job's Slack message, for noting a re-fire in its thread.
    slack_ts: str | None = None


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


def _key_part(value: str | None) -> str:
    if not value:
        return "-"
    # The key is persisted, so it is redacted like everything else (real names pass unchanged), and
    # percent-encoded so a '|' in a label value cannot forge another key.
    redacted = redact(value)
    part = quote(redacted, safe="")
    if len(part) > _KEY_PART_MAX:
        # Label values are unbounded and a btree entry is not.
        return "sha256:" + hashlib.sha256(redacted.encode()).hexdigest()
    return part


def dedup_key(alert: Alert) -> str:
    """`namespace|workload`, or `namespace|alertname` when the alert names no workload."""
    target = workload_of(alert) or alert.labels.get("alertname")
    return f"{_key_part(alert.labels.get('namespace'))}|{_key_part(target)}"


def _alert_json(alert: Alert) -> Jsonb:
    # Stored as Alertmanager sent it (aliases), redacted like everything persisted, as a one-element array so
    # `alerts || $1` appends it.
    return Jsonb([redact(alert.model_dump(mode="json", by_alias=True))])


class Queue:
    def __init__(
        self,
        pool: Pool,
        *,
        coalesce_window_s: int,
        base_backoff_s: int = 30,
        max_backoff_s: int = 900,
    ) -> None:
        self.pool = pool
        self.coalesce_window_s = coalesce_window_s
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s

    async def enqueue_or_coalesce(self, alert: Alert) -> Enqueued:
        """Attach `alert` to the live job for its key, else to a job with that key finished within the
        coalesce window (a re-fire), else start a new job."""
        key = dedup_key(alert)
        alerts = _alert_json(alert)
        async with self.pool.connection() as conn, conn.transaction():
            # A live job takes precedence: re-fires only attach to a finished job when nothing is in flight.
            cur = await conn.execute(
                """
                UPDATE investigations
                   SET refires = refires + 1, alerts = alerts || %(alerts)s, updated_at = now()
                 WHERE id = (
                        SELECT id FROM investigations
                         WHERE dedup_key = %(key)s AND state = 'done'
                           AND finished_at > now() - make_interval(secs => %(window)s)
                         ORDER BY finished_at DESC
                         LIMIT 1
                           FOR UPDATE)
                   AND NOT EXISTS (
                        SELECT 1 FROM investigations
                         WHERE dedup_key = %(key)s AND state IN ('ready', 'running'))
                RETURNING id, refires, slack_ts
                """,
                {"key": key, "alerts": alerts, "window": self.coalesce_window_s},
            )
            refired = await cur.fetchone()
            if refired is not None:
                return Enqueued(refired["id"], EnqueueOutcome.REFIRE, refired["refires"], refired["slack_ts"])
            # One statement, so two webhooks racing on the same key still end up with one job: the loser's
            # insert turns into the append.
            cur = await conn.execute(
                """
                INSERT INTO investigations (dedup_key, alerts) VALUES (%(key)s, %(alerts)s)
                ON CONFLICT (dedup_key) WHERE state IN ('ready', 'running')
                DO UPDATE SET alerts = investigations.alerts || EXCLUDED.alerts, updated_at = now()
                RETURNING id, (xmax = 0) AS inserted
                """,
                {"key": key, "alerts": alerts},
            )
            row = await cur.fetchone()
        assert row is not None  # noqa: S101  # INSERT ... RETURNING always returns the row
        outcome = EnqueueOutcome.NEW if row["inserted"] else EnqueueOutcome.COALESCED
        return Enqueued(row["id"], outcome)

    async def claim(self, worker_id: str, lease_s: int = DEFAULT_LEASE_S) -> Job | None:
        """Lease the next due job: a ready one whose `run_after` has passed, or a running one whose lease
        expired (its worker died). A reclaimed job that has used all its attempts is marked dead instead, and
        the claim moves on."""
        while True:
            async with self.pool.connection() as conn:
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

    async def _guarded(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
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
            {"id": job_id, "lease_id": lease_id, "data": Jsonb(redact(data))},
        )
        return row is not None

    async def complete(self, job_id: uuid.UUID, lease_id: uuid.UUID, result: Completion) -> bool:
        """Store the outcome and finish the job."""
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
                "verdict": None if result.verdict is None else Jsonb(redact(result.verdict)),
                "ledger": Jsonb(redact(result.ledger)),
                "stopped_by": result.stopped_by,
                "provider": result.provider,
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
                "error": redact(error),
                "base": self.base_backoff_s,
                "cap": self.max_backoff_s,
            },
        )
        return None if row is None else row["state"]

    async def record_slack(self, job_id: uuid.UUID, *, ts: str | None, error: str | None) -> None:
        """Remember the verdict message (for re-fire notes) or why posting it failed (redacted)."""
        async with self.pool.connection() as conn:
            await conn.execute(
                """
                UPDATE investigations
                   SET slack_ts = coalesce(%(ts)s, slack_ts), slack_error = %(error)s, updated_at = now()
                 WHERE id = %(id)s
                """,
                {"id": job_id, "ts": ts, "error": None if error is None else redact(error)},
            )
