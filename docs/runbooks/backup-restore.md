# Database backup and restore

Supabase's free tier keeps no backups worth relying on. `.github/workflows/backup.yml` takes a nightly
`pg_dump` (custom format), encrypts it with age to a public key, and uploads it to a Cloudflare R2 bucket.
Plaintext never touches the runner's disk.

Status: the workflow has been linted, never run on GitHub, and no restore has been performed. Run the restore
test below before you rely on it, and then once a quarter.

## Set up

1. Make an age key pair offline: `age-keygen -o sherlog-backup.key`. The public key is printed. Keep the
   private key file off the cluster and out of GitHub.
2. Create an R2 bucket and an API token that can write to it.
3. Add these repository secrets: `BACKUP_DATABASE_URL` (a role that can read every Sherlog table),
   `BACKUP_AGE_RECIPIENT` (the public key), `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_ENDPOINT`,
   `R2_BUCKET`. Until all six exist, the job skips with a notice and succeeds.
4. Run it once: `gh workflow run backup.yml`, then check the run summary for `uploaded sherlog/<time>.dump.age`.
5. Add a lifecycle rule to the bucket. The workflow never deletes old dumps, and a dump keeps data that
   retention has already removed from the database ([privacy.md](../privacy.md)).

## Restore

Into an empty database with pgvector available (Supabase and `pgvector/pgvector:pg16` both have it). The
dump comes from `pg_dump` 18, so restore with a client of version 18 or later. The commands assume
`R2_ENDPOINT`, `R2_BUCKET` and AWS credentials for R2 are set in your shell, and `TARGET_URL` points at the
target database.

```sh
aws s3 ls "s3://${R2_BUCKET}/sherlog/" --endpoint-url "$R2_ENDPOINT" --region auto
aws s3 cp "s3://${R2_BUCKET}/sherlog/<time>.dump.age" backup.dump.age --endpoint-url "$R2_ENDPOINT" --region auto
age --decrypt -i sherlog-backup.key -o backup.dump backup.dump.age
docker run --rm -i -e TARGET_URL postgres:18-bookworm \
  sh -c 'exec pg_restore --no-owner --no-privileges --dbname="$TARGET_URL"' < backup.dump
rm backup.dump
```

Then point Sherlog at it (`database_url` in the `sherlog` Secret) and upgrade the release. The migrate hook
finds every migration already applied. Check:

```sql
SELECT state, count(*) FROM investigations GROUP BY state;
SELECT max(created_at) FROM investigations;
```

The app role needs `SELECT, INSERT, UPDATE, DELETE` on the restored tables (ADR 0004). `--no-privileges`
drops the grants, so grant them again if the app connects as a different role from the one that restored.

## Restore test (quarterly)

Restore the newest dump into a throwaway local database and run the two queries above:

```sh
docker run -d --name sherlog-restore-test -e POSTGRES_PASSWORD=postgres -p 55433:5432 pgvector/pgvector:pg16
export TARGET_URL=postgresql://postgres:postgres@host.docker.internal:55433/postgres
```

`host.docker.internal` reaches the host from the restore container on Docker Desktop; on Linux, put both
containers on one Docker network instead. Remove the test container afterwards. The investigations' newest
`created_at` tells you how old the backup is.
