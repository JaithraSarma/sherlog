# Privacy: what data goes where

Sherlog runs in your own deployment with your own keys (ADR 0004). No data goes to the Sherlog project. This
page lists every place data leaves your cluster or is stored, what it contains, and how long it stays.

Before anything below happens, tool results, tool arguments, error text and log lines pass through
`sherlog.context.redact.redact`. It blanks values that look like credentials: keys named like passwords,
tokens or secrets, authorization headers, private keys, Secret `data`, registry auths, and env var values.
Secret objects are never read, and ConfigMaps are listed by metadata only, never their data. Redaction is
pattern-based, so it has gaps; they are listed under "Known redaction limits" in [ideas.md](ideas.md).

## What leaves the deployment

| Destination | When | What is sent | What is not sent |
|---|---|---|---|
| LLM provider: Groq by default, or OpenRouter, or a local Ollama (`SHERLOG_LLM_PROVIDERS`) | Every investigation with `SHERLOG_LLM_ENABLED` true (the default) | Reasoning model: the system prompt, an alert digest (labels and annotations, cut to 160 characters each), code-built digests of tool results of up to 1,500 characters each (events, workload status, metric series, log template records, ranked changes, dependencies), and the findings so far. Triage model: up to 12 redacted log templates of up to 240 characters each, per log query. | Raw log lines to the reasoning model; Secret values; ConfigMap data; env var values. |
| Slack (`slack.com`) | When an investigation ends, if `SHERLOG_SLACK_BOT_TOKEN` and `SHERLOG_SLACK_CHANNEL` are set | One message per investigation in the configured channel: the alert name and workload, the verdict's category, confidence, summary, culprit, recommendation and falsifier, a link to the viewer when `SHERLOG_UI_BASE_URL` is set, and a re-fire note in its thread. Dead jobs get a short "could not investigate" message with the redacted error. | Tool results, logs. Links other than the viewer's are removed, and unfurling is off. |
| GitHub API (`api.github.com`) | Deploy timeline, if `SHERLOG_GITHUB_REPOS` is set | Read requests for deployments and workflow runs of the configured repositories, authenticated with `SHERLOG_GITHUB_TOKEN` if set. | Anything from the cluster. |
| Cloudflare Workers AI (`api.cloudflare.com`) | Only with incident memory on (`SHERLOG_MEMORY_ENABLED`, off by default) | A signature string made of enum and id tokens: category, resource kinds, log signal names, log template ids (16 hex characters) and alert names. | Summaries, recommendations, event messages, log text. |
| OTLP collector | Only if `OTEL_EXPORTER_OTLP_ENDPOINT` is set | Spans for investigation phases and tool calls; exceptions as type and redacted message. | Raw exception messages and tracebacks. |
| Backup bucket (Cloudflare R2) | Nightly, only if the backup workflow's secrets are configured | A full `pg_dump` of the Sherlog database, encrypted with age to your public key before upload. | The private key, which stays with whoever restores. |

Prometheus, Loki and the Kubernetes API are read where they run; nothing is written to them.

## What is stored, and for how long

Everything is in your Postgres database. `sherlog maintain` (the chart runs it daily as a CronJob) deletes rows
older than `SHERLOG_RETENTION_DAYS`, default **14 days**:

| Data | Contents | Retention |
|---|---|---|
| `investigations` (state `done`) | Redacted alerts, verdict, findings ledger, checkpoint (tool results and counters), token and call counts | 14 days after it finished |
| `investigations` (state `dead`) | The same, plus the redacted last error | Kept until deleted by hand: it is the evidence for why the job failed |
| `tool_calls` | Every tool call's redacted arguments and full redacted response | 14 days, except calls of dead or still-running investigations, which stay with them |
| `llm_calls` | Model, provider, token counts, time. No prompt or completion text | 14 days (at least 1, since the daily breaker reads 24 hours) |
| `feedback` | Correct/Wrong votes; the voter is an HMAC of the Slack user id with `SHERLOG_USER_HASH_SALT`, not the id | Deleted with its investigation |
| `audit_log` | Maintenance counts, memory upkeep failures | Not deleted |
| `incident_memory` (memory on only) | Signature, embedding, category, culprit kind, namespace, workload, date, investigation id | Until votes stop confirming it or its workload is gone; not tied to the 14 days |

In the monitoring stack that `deploy/k3s-bootstrap` installs, Loki keeps logs for 7 days
(`retention_period: 168h`) and Prometheus keeps metrics for 7 days or 4 GB, whichever comes first. Backups, if enabled, are kept as long as your bucket keeps them: the workflow
never deletes old dumps, so a backup can hold data the database itself has already dropped. Set a lifecycle
rule on the bucket to match your retention.

The LLM provider, Slack, GitHub and Cloudflare keep what they receive under their own terms. Read those
terms before sending them data from a production cluster. Running the models on Ollama keeps prompts on your
own hardware.

## Who can read it

- The API's read routes need `SHERLOG_API_READ_TOKEN`.
- The web viewer holds that token on its server and has no login of its own. Anyone who can open the viewer
  can read every investigation, so it must sit behind your own access control ([ADR 0009](adr/0009-web-viewer-server-side-read-token.md)).
- Everyone in the configured Slack channel sees the verdicts.
