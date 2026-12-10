# Supabase project paused (database unavailable)

Supabase's free tier pauses a project after about a week without activity. Sherlog then cannot reach its
database. Alerts are refused, and nothing is investigated or posted. The same steps apply to any Postgres
outage.

## Symptoms

- `/readyz` on the API answers 503 `database unavailable`, so the API pod goes unready.
- Alertmanager's webhook deliveries to Sherlog fail.
- Worker logs repeat `database unavailable; retrying in N s: ...`, with the wait doubling up to a cap. The
  worker keeps running and does not crash.
- The `sherlog-migrate` hook fails on `helm upgrade`, and the `sherlog-maintain` CronJob's Jobs fail.

## Check

```sh
kubectl -n sherlog logs deploy/sherlog-worker --since=30m | grep "database unavailable"
kubectl -n sherlog get cronjob sherlog-maintain
kubectl -n sherlog get jobs
```

Then open the project in the Supabase dashboard and check whether it is paused.

## Fix

1. Restore (unpause) the project from the Supabase dashboard. This can take a few minutes.
2. Nothing in Sherlog needs a restart. The worker's backoff picks the database up again, and the API turns
   ready on its next probe. Alerts sent while it was down are lost unless Alertmanager re-sends them; firing
   alerts are re-sent at its `repeat_interval`.
3. Check that the daily `sherlog maintain` job is running. Its retention deletes and audit insert are real
   queries, and they are what keeps the project active. If it has been failing (for example on memory upkeep,
   which exits non-zero after retention has run), fix that. To run it once by hand:

   ```sh
   kubectl -n sherlog create job --from=cronjob/sherlog-maintain sherlog-maintain-manual
   ```

4. Confirm retention ran recently:

   ```sql
   SELECT max(at) FROM audit_log WHERE action = 'retention';
   ```

## Prevent

Keep the maintain CronJob enabled (`maintain.schedule` in the chart, daily by default). A project with no
Sherlog traffic for a week stays active as long as that job runs. If you have no backups yet, set them up now:
see [backup-restore.md](backup-restore.md).
