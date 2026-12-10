# Dead investigations in the queue

An investigation becomes `dead` when all of its attempts (`max_attempts`, 3 by default) failed with an
infrastructure error: the LLM provider, Prometheus, Loki, the Kubernetes API or the database was unreachable
or refused, or a worker died holding the lease on the last attempt. Failed attempts are retried with
exponential backoff (30 s, then 60 s, capped at 15 minutes). A bug in an investigation also fails the
attempt, and is logged with a traceback as `investigation failed with an unexpected error`.

Dead investigations are never deleted by retention: they and their tool calls are the evidence for why they
died.

## Symptoms

- `queue_depth{state="dead"}` above zero, or `investigations_total{outcome="dead"}` increasing.
- A "Sherlog could not investigate" message in Slack, with the redacted error.
- The web viewer lists the investigation with its last error.

## Check

```sql
SELECT id, dedup_key, attempts, max_attempts, last_error, created_at, finished_at
  FROM investigations
 WHERE state = 'dead'
 ORDER BY finished_at DESC LIMIT 20;
```

Group them by cause; the start of `last_error` is the exception type:

```sql
SELECT split_part(last_error, ':', 1) AS error, count(*)
  FROM investigations WHERE state = 'dead' GROUP BY 1 ORDER BY 2 DESC;
```

The tool calls each attempt made before it died:

```sql
SELECT attempt, step, tool, is_error, duration_ms, created_at
  FROM tool_calls WHERE investigation_id = '<id>' ORDER BY attempt, step;
```

Worker logs around the failure: `kubectl -n sherlog logs deploy/sherlog-worker --since=2h`.

## Fix

Fix the cause first; the error names it.

| `last_error` starts with | Cause | Runbook |
|---|---|---|
| `LLMUnavailable` | Provider quota, credentials (`credentials rejected (HTTP 401)`) or outage | [groq-429-breaker-tripped.md](groq-429-breaker-tripped.md) |
| `FrameworkError: loki ...` | Loki down, restarting or out of memory | [loki-oom.md](loki-oom.md) |
| `FrameworkError: prometheus ...` | Prometheus unreachable or returning 5xx | check the monitoring namespace |
| `DatabaseUnavailable` | Postgres unreachable or paused | [supabase-paused.md](supabase-paused.md) |
| `lease expired on the last attempt` | The worker was killed mid-run (OOM, eviction, node loss) | `kubectl -n sherlog describe pod -l app.kubernetes.io/component=worker` |

There is no command to re-run a dead investigation in v0.1, and setting it back to `ready` by hand does not
help: a ready job older than `SHERLOG_STALE_AFTER_S` (default one hour) is closed as stale before it is
claimed. If the alert is still firing, Alertmanager sends it again at its `repeat_interval`, and since a dead
job is not live, that creates a new investigation.

Dead rows accumulate on a small database. To remove old ones once you no longer need them (this deletes the
evidence; `feedback` rows go with them):

```sql
DELETE FROM tool_calls
 WHERE investigation_id IN (SELECT id::text FROM investigations
                             WHERE state = 'dead' AND finished_at < now() - interval '30 days');
DELETE FROM investigations WHERE state = 'dead' AND finished_at < now() - interval '30 days';
```
