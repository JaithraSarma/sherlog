"""Read side of investigations (API, Slack formatting) and the feedback/audit writes from Slack."""

import uuid
from datetime import datetime
from typing import Any, Literal

from psycopg.types.json import Jsonb
from pydantic import BaseModel

from sherlog.context.sanitize import untrusted_field
from sherlog.store.db import Pool, connection

State = Literal["ready", "running", "done", "dead"]
# The list's free-text fields are short: a label value and a one-line reason, not a log.
LIST_TEXT_MAX_CHARS = 160


class InvestigationSummary(BaseModel):
    id: uuid.UUID
    dedup_key: str
    state: State
    attempts: int
    refires: int
    primary_category: str | None
    created_at: datetime
    finished_at: datetime | None
    # Added after v0.1's first API cut; defaults keep older callers and clients working.
    alertname: str | None = None
    confidence: float | None = None
    # Why the last attempt failed: stored redacted, then whitelisted and capped for display like any other
    # attacker-influenced string (an exception message can quote tool or alert text).
    last_error: str | None = None


def _list_text(value: str | None) -> str | None:
    return None if value is None else untrusted_field(value, LIST_TEXT_MAX_CHARS)


class Investigation(BaseModel):
    id: uuid.UUID
    dedup_key: str
    alerts: list[dict[str, Any]]
    state: State
    attempts: int
    max_attempts: int
    last_error: str | None
    verdict: dict[str, Any] | None
    ledger: dict[str, Any] | None
    stopped_by: str | None
    provider: str | None
    tokens: int
    tool_calls: int
    refires: int
    slack_error: str | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None


class ToolStep(BaseModel):
    attempt: int
    step: int
    tool: str
    args: dict[str, Any]
    response: dict[str, Any]
    is_error: bool
    duration_ms: int
    truncated: bool
    created_at: datetime


async def list_investigations(pool: Pool, limit: int) -> list[InvestigationSummary]:
    """The newest `limit` investigations, with the first alert's name, the verdict's confidence and the last
    error for a list view."""
    async with connection(pool) as conn:
        cur = await conn.execute(
            """
            SELECT id, dedup_key, state, attempts, refires,
                   verdict ->> 'primary_category' AS primary_category, created_at, finished_at,
                   alerts -> 0 -> 'labels' ->> 'alertname' AS alertname,
                   -- Only a JSON number is cast, so a string or missing confidence reads as none. The verdict
                   -- schema bounds it to [0, 1]; a number beyond float8's range would still fail the cast.
                   CASE WHEN jsonb_typeof(verdict -> 'confidence') = 'number'
                        THEN (verdict -> 'confidence')::float8 END AS confidence,
                   last_error
              FROM investigations ORDER BY created_at DESC LIMIT %s
            """,
            (limit,),
        )
        rows = await cur.fetchall()
    return [
        InvestigationSummary.model_validate(
            row | {"alertname": _list_text(row["alertname"]), "last_error": _list_text(row["last_error"])}
        )
        for row in rows
    ]


async def get_investigation(pool: Pool, investigation_id: uuid.UUID) -> Investigation | None:
    async with connection(pool) as conn:
        cur = await conn.execute(
            f"SELECT {', '.join(Investigation.model_fields)} FROM investigations WHERE id = %s",  # noqa: S608  # field names, not input
            (investigation_id,),
        )
        row = await cur.fetchone()
    return None if row is None else Investigation.model_validate(row)


async def tool_steps(pool: Pool, investigation_id: uuid.UUID) -> list[ToolStep]:
    """Every recorded tool call of the investigation, in attempt and step order. Responses were redacted by
    the gateway before they were recorded."""
    async with connection(pool) as conn:
        cur = await conn.execute(
            """
            SELECT attempt, step, tool, args, response, is_error, duration_ms, truncated, created_at
              FROM tool_calls WHERE investigation_id = %s ORDER BY attempt, step
            """,
            (str(investigation_id),),
        )
        return [ToolStep.model_validate(row) for row in await cur.fetchall()]


async def record_feedback(
    pool: Pool, investigation_id: uuid.UUID, user_hash: str, verdict_correct: bool
) -> bool:
    """Store one person's vote on a verdict (a later vote replaces theirs) and audit it. False when the
    investigation does not exist."""
    async with connection(pool) as conn, conn.transaction():
        cur = await conn.execute(
            """
            INSERT INTO feedback (investigation_id, slack_user_hash, verdict_correct)
            SELECT id, %(user)s, %(correct)s FROM investigations WHERE id = %(id)s
            ON CONFLICT (investigation_id, slack_user_hash)
            DO UPDATE SET verdict_correct = EXCLUDED.verdict_correct, at = now()
            RETURNING investigation_id
            """,
            {"id": investigation_id, "user": user_hash, "correct": verdict_correct},
        )
        if await cur.fetchone() is None:
            return False
        await conn.execute(
            "INSERT INTO audit_log (actor, action, details) VALUES (%s, 'feedback', %s)",
            (
                f"slack:{user_hash}",
                Jsonb({"investigation_id": str(investigation_id), "verdict_correct": verdict_correct}),
            ),
        )
    return True


async def ping(pool: Pool, wait_s: float | None = None) -> None:
    """Round-trip to the database; raises a `psycopg.Error` if no connection is free within `wait_s`."""
    async with connection(pool, wait_s) as conn:
        await conn.execute("SELECT 1")
